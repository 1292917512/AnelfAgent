"""会话消息工具 — 对话历史的查阅 / 精确取回 / 追加 / 修改 / 清空 / 语义检索。

与 agent.memory.tools（长期记忆域）同包不同域：本会话消息存储（sqlite
conversation 表）的 AI 工具面；sqlite 访问与 scope 归一化复用 tools 的
共享辅助，embedding 经 memory_tools_port 晚绑定获取。

模型可按来源和平台 ID 回读原文及当前已知的编辑或撤回状态，当前会话未命中时，其他来源只作为带出处的候选。
精确命中按需返回邻接，跨会话候选上限 5 条、每条 160 字符。历史按行号续读，超预算只保留最近一页，不新增模型调用。
详情只随工具结果返回，原会话历史与缓存前缀沿用原文。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from agent.messages import (
    build_entity_scope,
    build_scope_id,
    build_session_scope_id,
    parse_entity_scope,
    parse_scope_id,
)
from agent.storage.work_history import HISTORY_DEPTH, WorkCoverage
from core.conversation_scope import current_scope
from core.log import log
from core.tags import etag_all, strip_message_meta_tags
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool

from .embedding import wake_embedding_worker
from .memory_utils import hash_text
from .note_references import Reference
from .tools import _deps, _get_sqlite, _normalize_scope_id

if TYPE_CHECKING:
    from agent.storage.sqlite_backend import SqliteBackend


def _get_channel_manager():
    from agent.channel import get_channel_manager
    return get_channel_manager()


@deferred_tool(
    group="memory", tags=["core", "heartbeat", "always"], source="mind.memory",
    description=(
        "列出所有会话记录（用户/群组），了解有哪些对话历史可查阅。"
        "返回各 scope 的消息数量，便于选择要操作的会话。"
        "跨频道协同时，先用此工具了解有哪些会话。"
    ),
)
async def list_conversations() -> str:
    """列出所有会话记录的 scope（用户/群组），了解有哪些对话历史。

    返回 scope_type（user/group）、scope_id（用户或群组 ID）和消息数量。
    可用于跨频道查看不同用户/群组的对话情况。
    """
    try:
        scopes = await _get_sqlite().list_conversation_scopes()
        return json.dumps({"scopes": scopes, "total": len(scopes)}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出会话")


@deferred_tool(
    group="memory", tags=["core", "heartbeat", "always"], source="mind.memory",
    description=(
        "读取最近对话原话。省略范围读取当前会话（含线程）及已登记的操作摘要。"
        "按返回的 scope_id 和 scope_type 配合 row_id 复查原文，用 before_id 向前翻页。"
    ),
)
async def get_conversation(
    scope_type: str = "", scope_id: str = "", limit: int = 30, row_id: int = 0,
    before_id: int = 0, offset: int = 0,
) -> str:
    """获取指定用户或群组的对话记录，按时间正序返回。

    Args:
        scope_type: 目标类型 user 或 group。省略范围时读取当前会话。
        scope_id: 频道和目标 ID（可含 #线程），也可传完整会话地址。
        limit: 最大返回条数，默认 30，最大 100。
        row_id: 精确读取指定会话中的一行，不与 before_id 混用。
        before_id: 传上一页的 next_before_id，读取更早的消息。
        offset: 长消息续读时，配合 row_id 传上次返回的 next_offset 字符位置。
    """
    try:
        scope_type, scope_id = _resolve_lookup_scope(scope_type, scope_id)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)
    if not scope_type or not scope_id:
        return tool_error("缺少完整会话范围", cause=ErrorCause.PARAM, retryable=False,
                          hint="使用 list_conversations 给出的 scope_type 和 scope_id。")
    if min(row_id, before_id, offset) < 0 or (row_id and before_id) or (offset and not row_id):
        return tool_error("行号和位置须非负，翻页用 before_id，长消息续读用 row_id 和 offset",
                          cause=ErrorCause.PARAM, retryable=False)
    try:
        sqlite = _get_sqlite()
        limit = max(1, min(limit, 100))
        active_scope = current_scope()
        scope = build_entity_scope(scope_type, "", scope_id)

        async def read(target: int = 0, before_ts: int | None = None) -> list[dict]:
            return await sqlite.fetch_conversation_with_id(
                scope_type=scope_type, scope_id=scope_id, visible_only=True, for_memory=scope != active_scope,
                limit=1 if target else limit + 1, row_id=target,
                before_id=before_id if before_ts is not None else None, before_ts_ns=before_ts,
            )

        if before_id:
            anchor = await read(before_id)
            if not anchor:
                return tool_error("当前范围内无法定位翻页起点", cause=ErrorCause.NOT_FOUND, retryable=False,
                                  hint="请使用同一会话返回的 next_before_id，或省略 before_id 重新读取。")
            records = await read(before_ts=int(anchor[0]["ts_ns"]))
        else:
            records = await read(row_id)

        items = [
            {"id": r["id"], "role": r["role"], "content": r["content"],
             "time": _format_conversation_time(int(r["ts_ns"]))}
            for r in records[-limit:]
        ]
        result: dict[str, Any] = {
            "scope": f"{scope_type}:{scope_id}", "scope_type": scope_type, "scope_id": scope_id,
            "count": len(items), "messages": items,
        }
        if len(records) > limit:
            result["next_before_id"] = items[0]["id"]
        if row_id and not items:
            result["hint"] = "该行在指定会话中不可见或不存在。请核对同一页的 scope_type、scope_id 和消息 id。"
        elif offset:
            # 从完整正文脱敏后再切片，避免偏移落在敏感值中间导致后半段漏出。
            from core.sanitizer import is_sanitize_enabled, sanitize_text

            content = str(items[0]["content"])
            if is_sanitize_enabled():
                content = sanitize_text(content)
            if offset >= len(content):
                return tool_error("续读位置已超出正文", cause=ErrorCause.PARAM, retryable=False,
                                  hint="请用同一 row_id 重新读取最新内容。")
            items[0]["content"] = content[offset:]
            result["offset"] = offset
        elif scope == active_scope:
            await _attach_work_previews(sqlite, scope, items)
        elif not items and parse_entity_scope(scope)[:3] == parse_entity_scope(active_scope)[:3]:
            result["hint"] = "此范围没有消息。要读取当前会话及其线程，请省略 scope_type 和 scope_id。"
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        return error_from_exception(e, action="获取会话记录")


async def _attach_work_previews(sqlite: SqliteBackend, scope: str, items: list[dict[str, Any]]) -> None:
    """仅为这次实际交付的系统消息附上当前版本的回执。"""
    parents = {item["id"]: item for item in items if item["role"] == "system"}
    if not parents:
        return
    try:
        rows = await sqlite.recent_work(scope, HISTORY_DEPTH)
    except Exception as exc:
        log(f"会话工作回执暂不可读：{type(exc).__name__}", "DEBUG", tag="记忆")
        return
    visible = [row for row in rows if row.row_id in parents and row.coverage != WorkCoverage.SUMMARY]
    for row in visible[:2]:
        reference = Reference("work", (scope, str(row.row_id), str(row.ts_ns)))
        parents[row.row_id]["work_receipt"] = {"reference": reference.key, **row.preview()}


def _format_conversation_time(ts_ns: int) -> str:
    """格式化纳秒时间戳为可读时间（对话工具统一格式）。"""
    import datetime
    return datetime.datetime.fromtimestamp(ts_ns // 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")


def _resolve_lookup_scope(scope_type: str, scope_id: str) -> tuple[str, str]:
    """行号查询和平台 ID 查询使用同一会话地址，显式冲突不回退到当前会话。"""
    kind, raw = (scope_type or "").strip().lower(), (scope_id or "").strip()
    if not kind and not raw:
        kind, adapter, base, session = parse_entity_scope(current_scope())
        return (kind, build_session_scope_id(adapter, base, session)) if kind else ("", "")
    # 工具结果中的展示地址与频道消息中的完整实体地址均可直接回读。
    prefix, _, tail = raw.partition(":")
    if prefix in {"user", "group"} and ":" in tail.partition("#")[0]:
        raw = build_entity_scope(prefix, "", tail)
    parsed, adapter, identity, session = parse_entity_scope(raw)
    if parsed and adapter and (not kind or parsed == kind):
        return parsed, build_session_scope_id(adapter, identity, session)
    if kind not in {"user", "group"} or not raw or (parsed and parsed != kind):
        raise ValueError("请提供一致的 user/group 与 scope_id，或完整会话地址")
    return kind, _normalize_scope_id(raw)


@deferred_tool(
    group="memory", tags=["core", "heartbeat", "always"], source="mind.memory",
    description=(
        "按 message_id 精确查找会话中的某条消息（含窗口外历史）。"
        "当看到 [reply_to:xxx] 需要原文、或 [message_id:xxx] 需要定位该条时使用；"
        "按来源核对，本会话未命中时，其他会话的同号消息仅作候选。"
        "与 recall_conversation（语义搜）互补：本工具按 ID 精确取回。"
    ),
)
async def lookup_message(
    message_id: str,
    scope_type: str = "",
    scope_id: str = "",
    context_before: int = 2,
    context_after: int = 2,
) -> str:
    """按 ``[message_id:xxx]`` 精确查找对话消息（含窗口外历史）。

    典型用法：当前消息带 ``[reply_to:abc]`` 且预览不够用时，
    传入 ``message_id=abc`` 取回被引用原文；也可直接用任意已知的 message_id。

    Args:
        message_id: 平台消息 ID（来自 [message_id:xxx] 或 [reply_to:xxx]）
        scope_type: 可选，user 或 group；为空则优先当前会话，仍无则跨会话搜索
        scope_id: 可选，用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
        context_before: 一并返回该消息之前的邻接条数，默认 2，最大 10
        context_after: 一并返回该消息之后的邻接条数，默认 2，最大 10
    """
    try:
        message_id = (message_id or "").strip()
        if not message_id:
            return tool_error("message_id 不能为空", cause=ErrorCause.PARAM, retryable=False)

        sqlite = _get_sqlite()
        try:
            st, sid = _resolve_lookup_scope(scope_type, scope_id)
        except ValueError as exc:
            return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)
        context_before = max(0, min(int(context_before), 10))
        context_after = max(0, min(int(context_after), 10))

        # 先在当前/指定 scope 内精确查；未命中且未强制指定 scope 时再跨会话兜底
        hits = await sqlite.find_conversation_by_message_id(
            message_id, scope_type=st, scope_id=sid, limit=5,
        )
        searched_global = not (st and sid)
        # 原生线程起点在上级会话。仅在会话本身明确声明这个根 ID 时回读原房间。
        if not hits and not searched_global:
            platform, room, session = parse_scope_id(sid)
            if platform and session == "thread:" + message_id:
                hits = await sqlite.find_conversation_by_message_id(
                    message_id, scope_type=st, scope_id=build_scope_id(platform, room), limit=5,
                )
        if not hits and not searched_global and not (scope_type.strip() or scope_id.strip()):
            hits = await sqlite.find_conversation_by_message_id(
                message_id, limit=5,
            )
            searched_global = True

        if not hits:
            return json.dumps({
                "found": False,
                "message_id": message_id,
                "scope": f"{st}:{sid}" if st and sid else "",
                "searched_global": searched_global or not (st and sid),
                "message": (
                    "未找到带有该平台 message_id 的记录。"
                    "便签消息链接末段是内容指纹；请把完整链接交给 navigate_memory 核验原消息。"
                ),
            }, ensure_ascii=False)

        if searched_global and (st or len(hits) > 1):
            return json.dumps({
                "found": False, "message_id": message_id, "scope": build_entity_scope(st, "", sid) if st else "",
                "searched_global": True,
                "candidates": [
                    {"scope": build_entity_scope(hit["scope_type"], "", hit["scope_id"]),
                     "role": hit["role"], "time": _format_conversation_time(hit["ts_ns"]),
                     "preview": strip_message_meta_tags(hit["content"]).strip()[:160]}
                    for hit in hits
                ],
                "hint": ("当前会话未命中。" if st else "消息 ID 有多处匹配。")
                        + "候选仅供联想，核实来源后用完整 scope_id 查阅原话。",
            }, ensure_ascii=False)
        primary = hits[0]
        revision = primary.get("revision")
        around = await sqlite.fetch_conversation_around(
            scope_type=primary["scope_type"],
            scope_id=primary["scope_id"],
            center_ts_ns=int(primary["ts_ns"]),
            center_id=int(primary["id"]),
            before=context_before,
            after=context_after,
        )

        def _item(row: dict, *, is_target: bool = False) -> dict:
            item = {
                "id": row["id"],
                "role": row["role"],
                "content": row["content"],
                "time": _format_conversation_time(int(row["ts_ns"])),
            }
            if is_target:
                origin = build_entity_scope(primary["scope_type"], "", primary["scope_id"])
                fingerprint = hash_text(row["role"] + "\n" + row["content"])
                item["reference"] = Reference("message", (origin, str(row["id"]), fingerprint)).key
                item["is_target"] = True
                item["message_id"] = primary.get("message_id", message_id)
                if revision:
                    tags = dict(reversed(etag_all(primary["content"], prefix_only=True)))
                    item.update(revision=revision, event_id=tags.get("event_id"), message_id=tags.get("message_id", message_id))
                if primary.get("reply_to"):
                    item["reply_to"] = primary["reply_to"]
            return item

        context_items = [
            _item(row, is_target=(row["id"] == primary["id"]))
            for row in around
        ]

        return json.dumps({
            "found": True,
            "message_id": message_id,
            "scope": f"{primary['scope_type']}:{primary['scope_id']}",
            "match_count": len(hits),
            "searched_global": searched_global,
            "target": _item(primary, is_target=True),
            "context": context_items,
            "hint": (
                "跨会话只找到这一处同号消息，请先核实来源。" if searched_global else
                "该消息已撤回，邻接里的旧版本只供核对发生经过。" if revision == "recall" else
                "原消息的附件已补齐，与先前说明属于同一次发言。" if revision == "attachment" else
                "按原话 ID 查询以最新已知编辑为准，按事件 ID 查询仅展示对应操作。" if revision else
                "按会话和消息 ID 命中，target 为最后保存的版本，context 含前后邻接。"
            ),
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查找消息")


@deferred_tool(
    group="memory", tags=["core", "heartbeat"], source="mind.memory",
    description=(
        "向指定用户或群组的会话追加一条消息记录。"
        "可用于跨频道协同时在另一个会话中留言或记录信息。"
        "注意：此工具只写入对话历史，不会实际发送消息到频道。"
    ),
)
async def add_conversation_message(
    scope_type: str,
    scope_id: str,
    role: str,
    content: str,
) -> str:
    """向指定用户或群组的会话追加一条消息记录。

    Args:
        scope_type: 范围类型（user 或 group）
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
        role: 消息角色（user 或 assistant）
        content: 消息内容
    """
    try:
        if role not in ("user", "assistant"):
            return tool_error("role 必须是 user 或 assistant", cause=ErrorCause.PARAM, retryable=False)
        if not content.strip():
            return tool_error("content 不能为空", cause=ErrorCause.PARAM, retryable=False)
        sqlite = _get_sqlite()
        scope_id = _normalize_scope_id(scope_id)
        await sqlite.append_conversation(
            scope_type=scope_type, scope_id=scope_id,
            role=role, content=content,
        )
        return json.dumps({
            "ok": True,
            "message": f"已向 {scope_type}:{scope_id} 追加消息",
            "role": role,
            "content_preview": content[:100],
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="追加会话消息")


@deferred_tool(
    group="memory", tags=["core", "heartbeat"], source="mind.memory",
    description=(
        "修改指定会话中的一条消息内容。"
        "需要先通过 get_conversation 获取消息的 row_id。"
    ),
)
async def update_conversation_message(row_id: int, new_content: str) -> str:
    """修改指定会话中的一条消息内容。

    Args:
        row_id: 消息的行 ID（通过 get_conversation 获取）
        new_content: 新的消息内容
    """
    try:
        if not new_content.strip():
            return tool_error("new_content 不能为空", cause=ErrorCause.PARAM, retryable=False)
        sqlite = _get_sqlite()
        updated = await sqlite.update_conversation_message(row_id, new_content)
        if not updated:
            return tool_error(f"消息 {row_id} 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
        return json.dumps({
            "ok": True,
            "message": f"消息 {row_id} 已更新",
            "new_content_preview": new_content[:100],
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="更新会话消息")


@deferred_tool(
    group="memory", tags=["core", "always"], source="mind.memory",
    description=(
        "列出所有已连接的通信频道及其状态。"
        "了解当前可用的频道、账号信息和连接状态。"
        "跨频道协同时，先用此工具了解有哪些频道可操作。"
    ),
)
async def list_active_channels() -> str:
    """列出所有已连接的通信频道及其状态。

    返回频道 ID、名称、类型、连接状态和账号信息。
    """
    try:
        cm = _get_channel_manager()
        channels = cm.list_channels()
        result = []
        for key, ch in channels.items():
            info = ch.get_status_info()
            result.append({
                "channel_id": key,
                "name": info.get("name", key),
                "type": info.get("type", "unknown"),
                "status": info.get("status", "unknown"),
                "bot_username": info.get("bot_username", ""),
                "self_id": info.get("self_id", ""),
                "capabilities": [c.value for c in ch.capabilities],
            })
        return json.dumps({
            "channels": result,
            "total": len(result),
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出频道")


@deferred_tool(
    group="memory", tags=["core", "heartbeat"], source="mind.memory",
    description=(
        "删除一条会话记录。需要先通过 get_conversation 获取消息的 row_id。"
        "可用于清理错误消息或敏感内容。"
    ),
)
async def delete_conversation_message(row_id: int) -> str:
    """删除一条会话记录。

    Args:
        row_id: 消息的行 ID（通过 get_conversation 获取）
    """
    try:
        await _get_sqlite().delete_conversation_by_id(row_id)
        return json.dumps({"ok": True, "message": f"消息 {row_id} 已删除"}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="删除会话消息")


@deferred_tool(
    group="memory", tags=["core", "heartbeat"], source="mind.memory",
    description=(
        "清空指定用户或群组的全部会话记录。"
        "此操作不可恢复，请谨慎使用。"
        "可用于重置与某用户/群组的对话历史。"
    ),
)
async def clear_conversation(scope_type: str, scope_id: str) -> str:
    """清空指定用户或群组的全部会话记录。

    Args:
        scope_type: 范围类型（user 或 group）
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
    """
    try:
        count = await _get_sqlite().clear_conversation(
            scope_type=scope_type, scope_id=_normalize_scope_id(scope_id),
        )
        return json.dumps({"ok": True, "cleared": count, "message": f"已清空 {scope_type}:{scope_id} 的 {count} 条记录"}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="清空会话记录")


@deferred_tool(
    group="memory", tags=["core", "heartbeat"], source="mind.memory",
    description=(
        "深度翻阅历史对话记录，语义搜索超出当前上下文窗口的旧聊天内容。"
        "当你隐约记得某件事但当前上下文中找不到时使用——就像翻阅自己的聊天记录。"
        "需要先通过 list_conversations 获取可用的 scope_type/scope_id。"
    ),
)
async def recall_conversation(
    query: str,
    scope_type: str,
    scope_id: str,
    limit: int = 5,
) -> str:
    """深度语义搜索历史对话（超出当前上下文窗口的部分）。

    Args:
        query: 要搜索的内容（自然语言描述，如"上次讨论的旅行计划"）
        scope_type: 对话类型（user 或 group）
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）（可通过 list_conversations 查看）
        limit: 最大返回条数，默认 5，最大 10
    """
    import time as _time

    try:
        from agent.config import get_config_provider
        _cfg = get_config_provider().mind
        max_results: int = _cfg.conv_recall_max_results
        min_score: float = _cfg.conv_recall_min_score
        scan_limit: int = _cfg.conv_recall_scan_limit
        skip_recent: int = get_config_provider().config.max_conversation_size
    except Exception as e:
        from core.log import log as _log
        _log(f"对话检索配置加载失败，使用默认值: {e}", "DEBUG")
        max_results, min_score, scan_limit, skip_recent = 10, 0.25, 500, 30

    try:
        sqlite = _get_sqlite()
        limit = max(1, min(limit, max_results))
        scope_id = _normalize_scope_id(scope_id)

        # 通知后台 worker 补齐缺失的 embedding（不阻塞本次检索）
        wake_embedding_worker()

        t0 = _time.monotonic()
        results: list[dict] = []

        deps = _deps()
        if deps is not None and deps.embedder and sqlite.can_search_vectors:
            query_vec = await deps.embedder.embed_query(query)
            if query_vec:
                results = await sqlite.search_conversation_vector(
                    scope_type, scope_id, query_vec,
                    limit=limit, skip_recent=skip_recent,
                    min_score=min_score, scan_limit=scan_limit,
                )

        # embedding 不可用或无结果时降级为关键词搜索（jieba 词级切分，
        # 中文对话无空格，按空格拆词基本拿不到有效关键词）
        if not results:
            from .store.tokenizer import tokenize_for_query
            keywords = tokenize_for_query(query)[:8]
            results = await sqlite.search_conversation_keyword(
                scope_type, scope_id, keywords, limit=limit, skip_recent=skip_recent,
            )

        elapsed_ms = round((_time.monotonic() - t0) * 1000)

        if not results:
            return json.dumps({
                "count": 0,
                "results": [],
                "message": "未找到相关历史对话",
                "elapsed_ms": elapsed_ms,
            }, ensure_ascii=False)

        items = []
        for r in results:
            items.append({
                "role": r["role"],
                "content": r["content"],
                "time": _format_conversation_time(int(r["ts_ns"])),
                "score": round(r.get("score", 0.0), 3),
            })

        return json.dumps({
            "count": len(items),
            "results": items,
            "elapsed_ms": elapsed_ms,
        }, ensure_ascii=False)

    except Exception as e:
        return error_from_exception(e, action="搜索历史对话")
