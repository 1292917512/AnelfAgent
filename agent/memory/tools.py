"""内部记忆工具 — Agent 大脑的长期记忆接口。

记忆是 Agent 的核心认知能力，MemoryStore / Embedder 引用经
``memory_tools_port`` 晚绑定端口分发（工具 import 时注册、拿不到构造参数；
由 agent.runtime.wiring 统一施绑）。

Model Experience：召回和联想统一返回出处、时间语义与材料指针；get_memory 可读出处与修订前摘录的版本。
每条结果增加短出处字段，不新增模型调用；仅进入工具结果，不触碰稳定前缀。
数据集目录工具读取最近确认的观测值及忙碌状态，增加几十 token，不调用模型、不改变前缀。
标签治理建议及每页最多 20 条豁免按需进入工具结果，不新增调用、不改变稳定前缀。
标签目录每页最多 20 条并附版本与续页游标；更新冲突通过工具错误要求重读，增量为几十 token。
按发生日查目录时，结果说明时间筛选的范围，并附原文归属和敏感标记；仅影响当次工具结果。
置顶涉及已有图关系的正文时单独判断归属，使用已有的判断通道。
Model Experience：指定标签可显式穿透归档并查看状态；forget 返回活动目标保护原因。
Token effect：每条归档结果增加时间与原因，拒绝归档时增加短提示，无新增模型调用。
Cache effect：只进入工具结果，不改变召回范围或稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, NamedTuple, Optional

from core.config import get_config_float, get_config_int
from core.entity import EntityRegistry
from core.latebind import LateBinding
from core.log import log
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool

from .dated_recall import DATE_MATCH_SCOPE, dated_evidence
from .embedding import Embedder, wake_embedding_worker
from .event_time import event_day
from .graph import entity_node_keys
from .graph.claims import RelationClaimError
from .hub import HUB_TAG
from .memory_store import MemoryStore
from .memory_types import MemoryEntry, MemorySearchResult, MemoryType
from .navigation import MemoryNavigation, memory_neighbors
from .note_references import Reference
from .probe import deep_probe_hub
from .provenance import merge_metadata, note_origin, recall_provenance, visible_provenance
from .recall_format import format_recall_result
from .store.tag_intel import ASSOC_PREFIXES, ENTITY_PREFIXES
from .tag_gate import enforce_tag_gate

EntityRegistry.register_group_order("memory", 10)


class MemoryToolDeps(NamedTuple):
    """记忆工具组运行时依赖（wiring 一次性施绑）。"""

    store: MemoryStore
    embedder: Optional[Embedder]
    navigation: MemoryNavigation | None = None


#: 记忆工具组依赖端口（bootstrap 经 agent.runtime.wiring 施绑）
memory_tools_port: LateBinding[MemoryToolDeps] = LateBinding("memory.tools")


def _deps() -> Optional[MemoryToolDeps]:
    """取记忆工具依赖（端口未施绑时返回 None，工具降级为未就绪错误）。"""
    return memory_tools_port.get() if memory_tools_port.bound else None


_TYPE_MAP = {
    "trait": MemoryType.ENTITY,
    "event": MemoryType.EPISODIC,
    "fact": MemoryType.SEMANTIC,
    "reflection": MemoryType.REFLECTION,
    "entity": MemoryType.ENTITY,
    "permanent": MemoryType.PERMANENT,
}


def _store_not_ready() -> str:
    """记忆存储未就绪的统一错误。"""
    return tool_error(
        "记忆系统未初始化",
        cause=ErrorCause.STATE,
        retryable=False,
        hint="记忆组件未初始化，请检查服务启动状态",
    )


def _cognee_not_ready() -> str:
    """Cognee 后端未就绪的统一错误。"""
    return tool_error(
        "Cognee 运行时未初始化",
        cause=ErrorCause.STATE,
        retryable=False,
        hint="Cognee 为可选记忆后端，请确认其已启用并完成初始化",
    )


@deferred_tool(group="memory", tags=["navigation"], source="mind.memory", concurrency_safe=True,
               description="沿便签、标签或 ./文件路径查原件和引用小节。支持 mem:编号 与 anelf-ref 链接，可核对版本、工作回执和目标步骤。")
async def navigate_memory(reference: str, offset: int = 0, limit: int = 8) -> str:
    """查阅 Anelf 已有的记忆关系。

    Args:
        reference: mem:ID、memory/ 下的 Markdown 路径、[project:名称]、./工作区文件或原件给出的 anelf-ref 引用。
        offset: 上次返回的 next_offset。
        limit: 每页引用数，最多 16。
    """
    from core.conversation_scope import current_scope

    deps = _deps()
    if not deps or deps.navigation is None:
        return _store_not_ready()
    ref = Reference.from_input(reference)
    if ref is None or offset < 0:
        return tool_error("无效的记忆引用或分页位置", cause=ErrorCause.PARAM, retryable=False)
    try:
        result = await deps.navigation.read(ref, current_scope(), offset=offset, limit=limit)
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="查阅记忆关联")


def _current_scope_tag() -> str:
    """从当前会话解析包含频道的实体标签，保留会话后缀；无频道时不猜测。

    memorize 未指定实体标签时自动补充，让记忆自动挂入关联网络。
    """
    try:
        from agent.messages import parse_entity_scope
        from core.conversation_scope import current_scope as get_current_scope

        kind, adapter, base_id, session_id = parse_entity_scope(get_current_scope())
        if kind and adapter and base_id:
            suffix = f"#{session_id}" if session_id else ""
            return f"{kind}:{adapter}:{base_id}{suffix}"
    except Exception as exc:
        log(f"记忆会话标签解析失败: {exc}", "DEBUG", tag="记忆")
    return ""


# ------------------------------------------------------------------
# 工具实现
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["always"],
    source="mind.memory",
    description="调整本轮召回策略 off/tags/fast/deep 与首轮深探开关；不会在执行中自动重启召回。不影响手动 recall。全局默认通过 update_entity_config 修改 memory_recall_level。",
)
async def set_recall_policy(level: str, tags: str = "", background: bool = True) -> str:
    """调整本轮准备策略；已有上下文保留，tags 为逗号分隔的精确记忆标签。"""
    from core.conversation_scope import current_scope

    from .recall_policy import RecallPolicy, set_turn_recall_policy

    try:
        policy = RecallPolicy.model_validate(
            {"level": level, "tags": [t.strip() for t in tags.split(",") if t.strip()], "background": background}
        )
        set_turn_recall_policy(policy, current_scope())
        return json.dumps(
            {
                "policy": policy.model_dump(),
                "scope": current_scope(),
                "effect": "仅更新本轮准备策略并停止在途检索；不触发新的自动召回，已注入内容保留。需要查询请调用 recall。",
            },
            ensure_ascii=False,
        )
    except ValueError as exc:
        return tool_error(
            str(exc),
            cause=ErrorCause.PARAM,
            retryable=False,
            hint="在对话轮次内使用 off/tags/fast/deep；标签采用记忆系统中的完整标签",
        )


@deferred_tool(
    group="memory",
    tags=["always"],
    source="mind.memory",
    timeout=300.0,
    description="将一条关键信息存入长期记忆（内容简洁精炼；type:permanent 为永久记忆）。"
    "先 recall 检查已有事实，修订已有内容用 update_memory；关系断言在图谱核验，猜想可记为反思。"
    "原生写入立即可查，Cognee 图谱异步跟进。返回 verdict 落盘裁决，落盘纪律见「记忆体系铁律」。",
)
async def memorize(
    content: str,
    tags: str = "",
    importance: float = 0.7,
    sensitivity: str = "normal",
    temporal_scope: str = "",
    linked_to: str = "",
) -> str:
    """将一条关键信息存入长期记忆。

    Args:
        content: 要记住的内容（简洁扼要，一两句话）
        tags: 标签，逗号分隔。前缀：type:(fact/event/permanent) user:频道:uid group:频道:id topic:主题 project:项目 skill:技能名 tag:自定义标签 goal:目标id。
            与某目标相关的记忆打 goal:xxx 标签，可在目标视角串联召回
        importance: 重要性 0-1，按校准表取值：0.9+ 身份级事实（姓名/生日/住址/重要关系、
            用户明确说"记住这个"）；0.8 长期偏好与习惯、重要约定与承诺；0.7 阶段性计划
            与近期动态；0.6 一般偏好线索；0.5 弱线索。主体是已相识的人时身份/关系级从高档。
            permanent 类型自动设为 1.0
        sensitivity: 私密度。normal（默认）/ private（他人私事）/ secret（高度敏感）；
            私事参与召回照常，转述边界见「记忆体系铁律」
        temporal_scope: 时间语义，仅事件/状态类填写：state=持续状态（如"在上海出差"，
            超期自动按过去时转述并降权）/ episode=一次性事件 / pattern=反复模式（默认）。
            稳定事实（fact）不填
        linked_to: 关联记忆 ID，逗号分隔（可选，最多 5 条）。仅挂「本条纠正/补充/
            依赖哪条既有记忆」的具体关系（如纠错教训挂被纠正的旧条目）——recall 命中
            关联方时会一跳带出本条；同主题关联是标签共现的职责，不要用 linked_to

    Returns:
        JSON 字符串。verdict 为落盘裁决：stored（新写入）/ updated（更新既有记忆）/
        skipped_duplicate（重复，未写入）。重复条目的收敛由记忆整理任务按铁律
        forget 处置（合并长文本会稀释 embedding 语义，写入路径不做多条合并）。
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        store = deps.store

        # 威胁扫描：记忆写入是注入持久化的关键路径，命中威胁模式时拒绝写入
        from agent.security.threat_scanner import first_threat_message, is_threat_scan_enabled

        if is_threat_scan_enabled():
            threat = first_threat_message(content, scope="strict")
            if threat:
                log(f"记忆写入被威胁扫描拦截: {threat}", "WARNING", tag="安全")
                return tool_error(
                    f"写入被拒绝：{threat}。请检查内容是否包含注入指令。",
                    cause=ErrorCause.PERMISSION,
                    retryable=False,
                )

        tag_list = _normalize_tags(tags)

        # 写入闸门：新标签的确定性归一与校验（只治理增量，既有形态不触碰）
        gate = await enforce_tag_gate(tag_list, store=store)
        if any(item["tag"].startswith(ENTITY_PREFIXES) for item in gate.dropped):
            return tool_error(
                "实体标签格式无效，未写入记忆",
                cause=ErrorCause.PARAM,
                retryable=False,
                hint="请从 memory_index 或会话身份核对 user:频道:ID / group:频道:ID；不猜测归属频道",
            )
        tag_list = gate.tags
        gate_summary = gate.summary()

        # 自动关联：未指定实体标签时，用当前对话 scope 补充（记忆自动挂到关联网络；
        # AI 显式指定的实体标签归属以其判定为准，不叠加 scope）
        if not any(t.startswith(ENTITY_PREFIXES) for t in tag_list):
            scope_tag = _current_scope_tag()
            if scope_tag:
                tag_list.append(scope_tag)

        mem_type = MemoryType.SEMANTIC
        for t in tag_list:
            if t.startswith("type:"):
                mem_type = _TYPE_MAP.get(t.split(":", 1)[1], MemoryType.SEMANTIC)
                break

        sensitivity = (sensitivity or "normal").strip().lower()
        if sensitivity not in ("normal", "private", "secret"):
            sensitivity = "normal"
        temporal_scope = (temporal_scope or "").strip().lower()
        if temporal_scope not in ("state", "episode", "pattern"):
            temporal_scope = ""
        link_ids = await _parse_linked_to(store, linked_to)
        from core.conversation_scope import current_scope

        metadata = {
            **note_origin(current_scope()),
            **({"sensitivity": sensitivity} if sensitivity != "normal" else {}),
            **({"temporal_scope": temporal_scope} if temporal_scope else {}),
            **({"linked_to": link_ids} if link_ids else {}),
        }
        if mem_type == MemoryType.PERMANENT:
            return await _upsert_permanent(content, tag_list, 1.0, metadata)

        # 第一级：正文与全部标签相同才直接拦截，修订与补充交给语义裁决。
        day = "" if mem_type is MemoryType.EPISODIC else None
        duplicate = await store.retain_exact_duplicate(content, tag_list, metadata, activity_date=day)
        if duplicate is not None:
            from . import metrics

            metrics.incr("write.dedup_rule_skip")
            return json.dumps(
                {
                    "ok": False,
                    "verdict": "skipped_duplicate",
                    "id": duplicate,
                    "message": "相同记忆已保留本次来源",
                },
                ensure_ascii=False,
            )

        # 第二级：LLM 语义裁决（事实演进 update / 语义重复 skip / 无重复 store）
        from .dedup import RetainedDuplicate, commit_dedup_target, gather_dedup_candidates, judge_write

        candidates = await gather_dedup_candidates(store, deps.embedder, content, activity_date=day)
        decision = await judge_write(content, candidates, tags=tag_list)
        committed = await commit_dedup_target(
            store, decision, content, tag_list, actor="tool:memorize", metadata=metadata,
        )
        if isinstance(committed, RetainedDuplicate):
            return json.dumps(
                {
                    "ok": False,
                    "verdict": "skipped_duplicate",
                    "id": committed.memory_id,
                    "message": f"已有等价记忆，跳过（{decision.get('reason', '语义重复')}）（未重复写入）",
                },
                ensure_ascii=False,
            )
        if committed is not None:
            wake_embedding_worker()
            return json.dumps(
                {
                    "ok": True,
                    "id": committed.id,
                    "action": "updated",
                    "verdict": "updated",
                    "message": "与既有记忆为同一事实，已合并更新",
                    "content_preview": committed.content[:100],
                    **({"tag_gate": gate_summary} if gate_summary else {}),
                },
                ensure_ascii=False,
            )

        entry = MemoryEntry(
            memory_type=mem_type,
            content=content,
            tags=tag_list,
            importance=max(0.0, min(1.0, importance)),
            metadata=metadata,
        )
        from .reflection_lifecycle import seed_reflection

        seed_reflection(entry)

        mid = await store.add(entry, actor="tool:memorize")
        wake_embedding_worker()
        result: Dict[str, Any] = {"ok": True, "id": mid, "verdict": "stored", "tags": tag_list}
        if gate_summary:
            result["tag_gate"] = gate_summary
        return json.dumps(result, ensure_ascii=False)
    except RelationClaimError as exc:
        return tool_error(str(exc), cause=ErrorCause.STATE, retryable=exc.retryable)
    except Exception as e:
        return error_from_exception(e, action="写入记忆")


def _normalize_tags(tags: str) -> list[str]:
    """标签规范化：trim、全角逗号/冒号归一、折叠内部空白、去重保序。"""
    import re

    out: list[str] = []
    for raw in re.split(r"[,，]", tags):
        tag = re.sub(r"\s+", " ", raw.strip().replace("：", ":"))
        if tag and tag not in out:
            out.append(tag)
    return out


_LINKED_TO_CAP = 5


async def _parse_linked_to(store: Any, linked_to: str) -> list[int]:
    """解析 linked_to 参数为合法记忆 id 列表（存在性校验，上限 _LINKED_TO_CAP）。"""
    ids: list[int] = []
    for s in (linked_to or "").replace("，", ",").split(","):
        s = s.strip().lstrip("#")
        if s.isdigit() and int(s) not in ids:
            ids.append(int(s))
    valid: list[int] = []
    for i in ids[:_LINKED_TO_CAP]:
        if await store.get(i) is not None:
            valid.append(i)
    return valid


async def _upsert_permanent(content: str, tag_list: list[str], importance: float, metadata: Dict[str, Any]) -> str:
    """永久记忆的 upsert：按非 type: 标签匹配已有条目，存在则更新，不存在则新增。

    主标签记忆（main:hub）只按 HUB_TAG 单标签匹配——AI 覆写时可自由附带
    其他标签，交集匹配会因此失配而创建出重复 hub。
    """
    deps = _deps()
    assert deps is not None  # 调用方 memorize 已做未就绪检查
    store = deps.store
    match_tags = [t for t in tag_list if not t.startswith("type:")]
    if HUB_TAG in match_tags:
        match_tags = [HUB_TAG]
    entry = MemoryEntry(
        memory_type=MemoryType.PERMANENT,
        content=content,
        tags=tag_list,
        importance=importance,
        metadata=metadata,
    )
    target = await store.find_permanent(match_tags) if HUB_TAG not in match_tags else None
    review = None
    if HUB_TAG not in match_tags and (target is None or target.content != content):
        review = await store.review_permanent_claim(content)
    created = False
    if target is None:
        target, created = await store.get_or_add_permanent(entry, match_tags, actor="tool:memorize", claim_review=review)
        if not created and review is not None and target.content != content:
            return tool_error("相同标签的永久记忆已由其他写入者创建，请重读后再修改", cause=ErrorCause.STATE, retryable=True)
    if not created:
        old_preview = target.content[:60]
        target.content = content
        target.tags = tag_list
        target.importance = importance
        target.metadata = merge_metadata(target.metadata, metadata)
        if not await store.update(target, actor="tool:memorize", expected_version=target.version, claim_review=review):
            return tool_error("永久记忆在编辑期间已变更，请重读后再修改", cause=ErrorCause.STATE, retryable=True)
        wake_embedding_worker()
        return json.dumps(
            {
                "ok": True,
                "id": target.id,
                "action": "updated",
                "verdict": "updated",
                "old_preview": old_preview,
                "tags": tag_list,
            },
            ensure_ascii=False,
        )

    wake_embedding_worker()
    return json.dumps(
        {
            "ok": True,
            "id": target.id,
            "action": "created",
            "verdict": "stored",
            "tags": tag_list,
        },
        ensure_ascii=False,
    )


@deferred_tool(
    group="memory",
    tags=["always"],
    source="mind.memory",
    description="检索缺少的历史事实。已有原文足够即可作答；同一问题只发一次查询，看结果再决定补查。"
    "shallow 查明确事实，deep 追关系和因果，overview 含 deep 并综合有效摘要。"
    "tags 只加权；filter_tags/全部、filter_any/任一、filter_not/排除限定范围。标签可查 memory_index。"
    "按 mem:ID 用 get_memory 回读；便签按章节行号读。score 表示排序，图谱综合和关联线索须核对原文。"
    "按发生日查询用 memory_index(activity_from, activity_to)。partial/native_only 表示覆盖有限，conflicts 须先核对。"
    "forgotten 中 archived 可恢复，tombstone 仅余墓碑。",
    schema_extra={
        "depth": {"enum": ["shallow", "deep", "overview"]},
        "limit": {"minimum": 1, "maximum": 20},
        "min_score": {"minimum": 0, "maximum": 1},
    },
)
async def recall(
    query: str,
    tags: str = "",
    limit: int = 5,
    min_score: float = 0.0,
    depth: str = "shallow",
    filter_tags: str = "",
    filter_any: str = "",
    filter_not: str = "",
) -> str:
    """在长期记忆中语义搜索（同时检索 memories 表和 MD 文件索引）。

    Args:
        query: 一次写出完整信息需求（自然语言）；内部扩展检索，不必拆成多条相近查询并行调用
        tags: 可选标签加权，逗号分隔（如 user:123），命中加分但不过滤
        limit: 最大返回数量，默认 5
        min_score: 最低相关度过滤（0-1，相对最高分归一化）。默认 0 不过滤；
            需要精确模式减少噪音时建议 0.5~0.7，只保留高相关记忆
        depth: 召回深度。shallow（默认）快速混合检索；deep 追加知识图谱检索、
            扩大候选池并做二跳标签联想，覆盖更全但更慢；overview 使用已刷新的全局摘要综合回答，
            摘要失效时退回事实检索。一次选择一档，收到结果后再按缺失信息补查。
        filter_tags: 硬过滤标签，逗号分隔。结果必须包含全部指定标签；
            末尾 /* 匹配该标签及 / 分隔的后代。便签按同一小节的显式标签匹配。
        filter_any: 至少包含其中一个标签，逗号分隔。
        filter_not: 排除包含任一指定标签的结果，逗号分隔。
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        store = deps.store

        depth = depth.strip().lower()
        if depth not in {"shallow", "deep", "overview"} or not 1 <= limit <= 20 or not 0 <= min_score <= 1:
            return tool_error(
                "无效的召回参数",
                cause=ErrorCause.PARAM,
                retryable=False,
                hint="depth 使用 shallow/deep/overview，limit 为 1–20，min_score 为 0–1",
            )
        tag_list = _normalize_tags(tags) or None
        from .tag_query import TagQuery

        tag_query = TagQuery(
            all_of=tuple(_normalize_tags(filter_tags)),
            any_of=tuple(_normalize_tags(filter_any)),
            none_of=tuple(_normalize_tags(filter_not)),
        )
        hard_tags = tag_query.active
        is_deep = depth.strip().lower() in {"deep", "overview"}

        # 查询提及识别：查询文本中提到的已知实体/话题自动转为标签加权
        mention_tags = await store.extract_query_mentions(query)
        if mention_tags:
            tag_list = list(dict.fromkeys((tag_list or []) + mention_tags))

        query_vec = None
        if deps.embedder:
            query_vec = await deps.embedder.embed_query(query)

        from .cognee.config import load_cognee_config
        from .cognee.fusion import RecallDiagnostics, federated_search
        from .cognee.runtime import get_cognee_client

        cognee_config = load_cognee_config()
        entity_scope = ""
        for tag in tag_list or []:
            if tag.startswith(ENTITY_PREFIXES):
                scope_type, scope_id = tag.split(":", 1)
                from agent.messages import build_entity_scope

                adapter, separator, base_id = scope_id.partition(":")
                entity_scope = build_entity_scope(
                    scope_type, adapter if separator else "", base_id if separator else adapter
                )
                break
        pool_multiplier = cognee_config.recall_pool_multiplier * (2 if is_deep else 1)
        # 实体标签 → 图谱节点：邻域查询（relations 字段）与 cognee node_name
        # 定向检索共用——聊天对象明确时定向检索精度远高于泛化语义检索
        node_keys = entity_node_keys(tag_list, entity_scope, adapter=_current_scope_adapter())
        # 遗忘层兜底与主检索并行：归档（可恢复）+ 墓碑（仅痕迹）统一打分
        diagnostics = RecallDiagnostics()
        lexical_sources: list[MemorySearchResult] | None = [] if is_deep and not hard_tags and min_score == 0 else None
        results, forgotten = await asyncio.gather(
            federated_search(
                store.search_unified(
                    query=query,
                    query_vec=query_vec,
                    query_tags=tag_list,
                    limit=limit * pool_multiplier,
                    tag_query=tag_query, evidence_candidates=lexical_sources,
                ),
                query=query,
                client=get_cognee_client(),
                config=cognee_config,
                limit=limit,
                tag_query=tag_query,
                query_tags=tag_list,
                deep=is_deep,
                overview=depth == "overview",
                diagnostics=diagnostics,
                resolve_sources=store.resolve_memory_references,
                node_names=list(dict.fromkeys((tag_list or []) + node_keys)) or None,
            ),
            store.search_forgotten(
                query,
                query_vec,
                limit=get_config_int("memory_forgotten_recall_limit", 3),
            ),
        )

        if min_score > 0:
            results = [r for r in results if r.score >= min_score]

        from .note_navigation import recheck_note_hits, resolve_note_links
        results = await recheck_note_hits(store, results)
        mem_ids = [int(r.id.split(":")[1]) for r in results if r.source == "memory" and r.id.startswith("mem:")]
        if mem_ids:
            await store.record_access(mem_ids)

        from core.conversation_scope import current_scope

        consumer_scope = current_scope()
        if lexical_sources:
            from .evidence_followup import follow_evidence

            results = await follow_evidence(store, query, consumer_scope, results, results, limit=limit,
                                            deadline=asyncio.get_running_loop().time() + 1.15,
                                            explicit_only=True, lexical_sources=lexical_sources)
        deep_probe_hub.record(consumer_scope, results=results)

        items = [format_recall_result(r) for r in results]

        # 遗忘层采纳规则：向量强匹配（≥ 配置阈值）随时浮现；
        # 关键词弱命中只在常规检索无果时出现（"似曾相识"而非干扰）
        archive_min = get_config_float("memory_archive_recall_min_score", 0.5)
        main_empty = not results
        forgotten_items = [
            item
            for item in forgotten
            if not hard_tags and (item["score"] >= archive_min or (main_empty and item["score"] >= 0.25))
        ]
        forgotten_out = [_format_forgotten_item(item) for item in forgotten_items]

        # 关联扩展：沿标签网络联想相关记忆（想到一件事 → 唤起相关的事）
        if hard_tags:
            related_items = []
        elif is_deep:
            related_items = await _recall_associations_deep(results, mem_ids)
        else:
            related_items = await _recall_associations(results, mem_ids)

        calendar: list[MemorySearchResult] = []
        if not hard_tags:
            budget = 6 if is_deep else 3
            links = await resolve_note_links(store, results, consumer_scope)
            if min_score == 0:
                seen = {item.memory_reference() for item in (*results, *links)}
                calendar = (await dated_evidence(store, query, consumer_scope, seen))[:budget - len(links)]
            additions = [(item, "note") for item in links] + [(item, "event_day") for item in calendar]
            if additions:
                linked_ids = {item.id for item, _ in additions}
                related_items = [
                    *({**format_recall_result(item), "related": True, "hop": kind} for item, kind in additions),
                    *(item for item in related_items if item["id"] not in linked_ids),
                ][:budget]
                deep_probe_hub.record(consumer_scope, results=[item for item, _ in additions])

        # 深度召回追加关系网络邻域：查询涉及的实体在图谱中的已知关系
        relations: list[str] = []
        if is_deep and node_keys and not hard_tags:
            from .graph import format_triple

            edges = await store.graph.edges_for_scopes(node_keys, limit=10)
            relations = [format_triple(e) for e in edges]
            # 工具返回的关系边同样入账本：异步深探不重复注入 AI 已取回的关系
            deep_probe_hub.record(
                consumer_scope,
                edge_ids=(int(e["id"]) for e in edges),
            )

        return json.dumps(
            {
                "count": len(items),
                "depth": depth,
                "retrieval": diagnostics.result(),
                **(
                    {
                        "retrieval_hint": "本次未覆盖完整图谱，保留已找到的原生证据。索引未就绪/有积压可查看 cognee_status；空结果不代表事实不存在。"
                    }
                    if diagnostics.result()["status"] != "complete"
                    else {}
                ),
                **(
                    {
                        "overview_hint": "本次未使用全局摘要。需要主题综合时，先从 list_cognee_datasets 选择当前数据集，"
                        "用 improve_cognee_dataset(action='summary') 刷新后再查询；普通事实查询无需刷新。"
                    }
                    if depth == "overview" and not diagnostics.summary_used
                    else {}
                ),
                "results": items,
                "related": related_items,
                **({"match_scope": DATE_MATCH_SCOPE} if calendar else {}),
                **({"relations": relations} if relations else {}),
                **(
                    {
                        "forgotten": forgotten_out,
                        "forgotten_hint": "以下为已遗忘的记忆，不参与常规召回。"
                        "kind=archived 的可经 restore_memory(id) 恢复到活跃记忆库；"
                        "kind=tombstone 的原文已物理删除仅剩梗概，重建事实时请先核对可用来源。",
                    }
                    if forgotten_out
                    else {}
                ),
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="搜索记忆")


def _format_forgotten_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """遗忘层检索项 → 工具输出格式（归档可恢复 / 墓碑仅梗概）。"""
    base: Dict[str, Any] = {
        "kind": item["kind"],
        "type": item["type"],
        "tags": item["tags"],
        "score": round(float(item["score"]), 3),
        "reason": item["reason"],
    }
    if item["kind"] == "archived":
        from .provenance import visible_provenance

        return {
            "id": item["id"],
            **base,
            "content": str(item["content"])[:300],
            "archived_at": time.strftime("%Y-%m-%d", time.localtime(item["archived_at"])),
            "restorable": True,
            "provenance": visible_provenance(item.get("provenance", {})),
            "sensitivity": item.get("sensitivity", "normal"),
            **({"time": time.strftime("%Y-%m-%d", time.localtime(item["timestamp"]))} if item.get("timestamp") else {}),
        }
    return {
        "id": item["memory_id"],
        **base,
        **{key: item[key] for key in ("gist", "sensitivity", "gist_withheld") if key in item},
        "purged_at": time.strftime("%Y-%m-%d", time.localtime(item["purged_at"])),
        "restorable": False,
        "provenance": {"attribution": "unrecorded", "kind": "tombstone_gist"},
    }


async def _recall_associations(
    results: list[MemorySearchResult],
    existing_mem_ids: list[int],
    *,
    max_related: int = 3,
) -> list[Dict[str, Any]]:
    """沿主结果的关联网络联想相关记忆（linked_to 显式链接优先，标签共现补充）。"""
    deps = _deps()
    if deps is None or not results:
        return []
    store = deps.store

    out: list[Dict[str, Any]] = []
    seen = set(existing_mem_ids)
    # linked_to 一跳带出：主结果条目显式声明的「纠正/补充/依赖」目标——
    # 强于统计联想的语义关联（纠错记忆挂在被纠正条目上，命中即带出），优先占位
    for mid in existing_mem_ids[:5]:
        if len(out) >= max_related:
            break
        source_entry = await store.get(mid)
        if source_entry is None:
            continue
        for lid in [i for i in source_entry.metadata.get("linked_to", []) if isinstance(i, int)]:
            if len(out) >= max_related:
                break
            if lid in seen:
                continue
            target = await store.get(lid)
            if target is None or target.importance <= 0 or target.id is None:
                continue
            seen.add(lid)
            out.append(
                {
                    **format_recall_result(MemorySearchResult.from_entry(target, 0.9)),
                    "related": True,
                    "hop": "link",
                    "linked_from": mid,
                }
            )

    assoc_tags: list[str] = []
    for r in results:
        for tag in r.tags:
            if tag.startswith(ASSOC_PREFIXES) and tag not in assoc_tags:
                assoc_tags.append(tag)
    if assoc_tags and len(out) < max_related:
        # 种子三层扩展（图谱邻居 + 标签共现）
        assoc_tags = await store.expand_tag_seeds(assoc_tags)
        related = await store.search_associative(
            assoc_tags,
            exclude_ids=seen,
            limit=max_related - len(out),
        )
        out.extend(
            [
                {
                    **format_recall_result(MemorySearchResult.from_entry(entry, score)),
                    "related": True,
                }
                for entry, score in related
            ]
        )
    return out


async def _recall_associations_deep(
    results: list[MemorySearchResult],
    existing_mem_ids: list[int],
    *,
    max_related: int = 6,
) -> list[Dict[str, Any]]:
    """深度联想：在一跳基础上再做二跳扩展（联想链），第二跳分数打 0.75 折。

    一跳种子除主结果标签外，还会从 cognee 高分命中（score ≥ 0.5）的
    provenance.anelf_memory_id 回库取对应记忆的标签——图谱先找到方向，
    再回向量库深潜提取相邻记忆。
    """
    seed_results = results
    deps = _deps()
    store = deps.store if deps else None
    if store is not None:
        extra_tags: list[str] = []
        for r in results:
            if not r.source.startswith("cognee") or r.score < 0.5:
                continue
            mem_id = r.provenance.get("anelf_memory_id")
            if not mem_id:
                continue
            try:
                entry = await store.get(int(mem_id))
            except (TypeError, ValueError):
                continue
            if entry:
                for tag in entry.tags:
                    if tag.startswith(ASSOC_PREFIXES) and tag not in extra_tags:
                        extra_tags.append(tag)
        if extra_tags:
            seed_results = list(results) + [MemorySearchResult(id="seed", snippet="", score=0.0, tags=extra_tags)]

    hop1 = await _recall_associations(seed_results, existing_mem_ids, max_related=max_related)
    if store is None or len(hop1) >= max_related:
        return hop1

    seen_ids = set(existing_mem_ids)
    hop1_tags: list[str] = []
    for item in hop1:
        mem_id = int(str(item["id"]).split(":")[1])
        seen_ids.add(mem_id)
        for tag in item["tags"]:
            if tag.startswith(ASSOC_PREFIXES) and tag not in hop1_tags:
                hop1_tags.append(tag)
    if not hop1_tags:
        return hop1

    hop2 = await store.search_associative(
        hop1_tags,
        exclude_ids=seen_ids,
        limit=max_related - len(hop1),
    )
    for entry, score in hop2:
        hop1.append(
            {
                **format_recall_result(MemorySearchResult.from_entry(entry, score * 0.75)),
                "related": True,
                "hop": 2,
            }
        )
    return hop1


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="浏览记忆索引。按 tag 或发生日期（activity_from、activity_to）查原始条目，可组合；均省略时返回标签统计。日期目录只覆盖已记录发生日的记忆。",
)
async def memory_index(
    tag: str = "", exemptions_offset: int = 0, before_id: int = 0, include_archived: bool = False,
    activity_from: str = "", activity_to: str = "",
) -> str:
    """浏览记忆索引（包含 memories 表和文件索引统计）。

    Args:
        tag: 可选，指定标签查看其下的记忆（如 user:qq:123）
        exemptions_offset: 标签统计中豁免项的分页偏移，续页使用 tag_exemptions_next_offset
        before_id: 条目目录续页游标，首屏传 0，续页使用 next_before_id；新写入从首屏查看
        include_archived: 指定 tag 时同时查询归档，返回状态与归档原因；默认仅活跃条目
        activity_from: 发生日 YYYY-MM-DD，单传查当天；相对日期先按对话时间换算
        activity_to: 可选的末日 YYYY-MM-DD，包含首尾两天；须同时给出 activity_from
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        store = deps.store

        activity_dates = None
        if activity_from or activity_to:
            start = event_day(activity_from)
            end = event_day(activity_to) if activity_to else start
            if start is None or end is None or start > end:
                return tool_error("请用 YYYY-MM-DD 指定 activity_from，activity_to 须在同日或以后",
                                  cause=ErrorCause.PARAM, retryable=False)
            activity_dates = (start, end)
        if before_id < 0 or (before_id and not (tag or activity_dates)):
            return tool_error("before_id 须为非负数，且仅用于条目分页", cause=ErrorCause.PARAM, retryable=False)
        if include_archived and not tag:
            return tool_error("穿透归档须指定 tag", cause=ErrorCause.PARAM, retryable=False)

        if not tag and activity_dates is None:
            if exemptions_offset < 0:
                return tool_error("分页偏移不能为负数", cause=ErrorCause.PARAM, retryable=False)
            tag_counts = await store.list_tags(fresh=True)
            total = await store.count()
            index_status = await store.get_index_status()
            merge_candidates = await store.tag_merge_candidates(limit=20)
            exemptions = await store.list_tag_exemptions(limit=21, offset=exemptions_offset)
            return json.dumps(
                {
                    "total_memories": total,
                    "tags": tag_counts,
                    "index": index_status,
                    "tag_exemptions": exemptions[:20],
                    "tag_exemptions_next_offset": exemptions_offset + 20 if len(exemptions) > 20 else None,
                    **(
                        {
                            "tag_merge_candidates": merge_candidates,
                            "tag_merge_hint": "标签归并候选（事实归系统、决策归你）：逐对确认后"
                            "按 memory_index(tag=from) 的 next_before_id 续页，"
                            "经 update_memory 携带条目 version 作为 expected_version 改挂 into 标签；判定误报/"
                            "设计使然的候选对用 tag_curation_exempt 登记豁免（signature 取候选的"
                            " exempt_signature 原样回传），系统不再列入议程",
                        }
                        if merge_candidates
                        else {}
                    ),
                },
                ensure_ascii=False,
            )

        entries, total, next_id = await store.list_tag_page(
            tag, before_id=before_id, include_archived=include_archived, activity_dates=activity_dates,
        )
        items = [
            {
                "id": e.id,
                "version": e.version,
                "summary": e.content[:80],
                "tags": e.tags,
                "importance": round(e.importance, 2),
                **({"provenance": visible_provenance(recall_provenance(e.metadata, source=e.source))}
                   if activity_dates else {}),
                **({"sensitivity": e.metadata["sensitivity"]}
                   if activity_dates and e.metadata.get("sensitivity") in ("private", "secret") else {}),
                **({
                    "status": "archived" if e.archived_at else "active",
                    **({"archived_at": e.archived_at, "archive_reason": e.archive_reason} if e.archived_at else {}),
                } if include_archived else {}),
            }
            for e in entries
        ]
        return json.dumps({
            "tag": tag, "count": len(items), "total": total, "next_before_id": next_id, "memories": items,
            **({"match_scope": DATE_MATCH_SCOPE} if activity_dates and items else {}),
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="读取记忆索引")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "登记/撤销标签归并候选豁免：对归并议程中判定为误报或设计使然的候选对"
        "（如确认应为独立话题的包含关系对），登记豁免让系统不再将其列入议程——"
        "根治同一批候选被反复复核。豁免结论随 memory_index 展示供复核，误判可撤销。"
    ),
)
async def tag_curation_exempt(
    kind: str,
    signature: str,
    reason: str = "",
    revoke: bool = False,
) -> str:
    """登记或撤销一条标签归并候选豁免。

    Args:
        kind: 豁免类型：form_variant（写法变体）/ containment（包含关系）
        signature: 豁免签名——取候选的 exempt_signature 字段原样回传即可
        reason: 豁免理由（必填更佳，供日后复核）
        revoke: true 时撤销该豁免（议程恢复生产该候选）
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        store = deps.store
        kind = kind.strip()
        if kind not in ("form_variant", "containment"):
            return tool_error(
                f"未知豁免类型: {kind}（可选 form_variant / containment）",
                cause=ErrorCause.PARAM,
                retryable=False,
            )
        if revoke:
            ok = await store.revoke_tag_exemption(kind, signature)
            if not ok:
                return tool_error(
                    "未找到生效中的该豁免",
                    cause=ErrorCause.NOT_FOUND,
                    retryable=False,
                )
            return json.dumps({"ok": True, "revoked": True, "kind": kind, "signature": signature}, ensure_ascii=False)
        result = await store.set_tag_exemption(
            kind,
            signature,
            reason=reason,
            actor="tool:tag_exempt",
        )
        return json.dumps({"ok": True, **result}, ensure_ascii=False)
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM, retryable=False)
    except Exception as e:
        return error_from_exception(e, action="登记标签豁免")


def _audit_event_view(event: dict[str, Any]) -> dict[str, Any]:
    """标明更新审计摘录所来自的旧版本；缺版本的既有事件保持原样。"""
    view: dict[str, Any] = {"action": event["action"], "actor": event.get("actor") or "",
                            "time": time.strftime("%m-%d %H:%M", time.localtime(event["timestamp"]))}
    if detail := event.get("detail"):
        view["detail"] = detail[:60]
        if event["action"] == "update" and isinstance(data := event.get("data"), dict):
            version = data.get("version")
            if isinstance(version, int) and version > 1:
                view.update(detail_version=version - 1, version_after=version)
    return view


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="按 mem:ID 回读当前原文、归属与变更史。旧编号沿合并链解析；归档与墓碑注明状态。引用线索或修订前，核对原文支持的对象与事实。",
)
async def get_memory(memory_id: int) -> str:
    """按 ID 获取一条记忆的完整信息。

    Args:
        memory_id: 数字记忆 ID；recall 的 memory_id 可直接传入，mem:7 对应 7。Cognee 图谱 ID 不能用于此接口。
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        store = deps.store
        resolution = await store.resolve(memory_id)
        status = resolution["status"]
        chain: list[int] = list(resolution.get("chain") or [])
        if status == "missing":
            return tool_error(f"记忆 {memory_id} 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
        if status == "archived":
            row = resolution["row"]
            return json.dumps(
                {
                    "ok": True,
                    "status": "archived",
                    "id": row["id"],
                    "content": row["content"][:300],
                    "type": row["type"],
                    "tags": row["tags"],
                    "archived_at": time.strftime("%Y-%m-%d", time.localtime(row["archived_at"])),
                    "reason": row["reason"],
                    "provenance": recall_provenance(row["metadata"], source=row["source"]),
                    "sensitivity": row["metadata"].get("sensitivity", "normal"),
                    "timestamp": row["timestamp"],
                    **({"redirect_chain": chain} if chain else {}),
                    "hint": "已归档（不参与召回）；可 restore_memory 恢复到活跃记忆库",
                },
                ensure_ascii=False,
            )
        if status == "tombstone":
            row = resolution["row"]
            redirect = row.get("redirect_to")
            return json.dumps(
                {
                    "ok": True,
                    "status": "tombstone",
                    "id": row["memory_id"],
                    **{key: row[key] for key in ("gist", "sensitivity", "gist_withheld") if key in row},
                    "type": row["type"],
                    "tags": row["tags"],
                    "purged_at": time.strftime("%Y-%m-%d", time.localtime(row["purged_at"])),
                    **({"redirect_chain": chain} if chain else {}),
                    **({"redirect_to": redirect} if redirect else {}),
                    "hint": (f"原文已清理，保留并入指针 #{redirect}，可 get_memory 查看" if redirect
                             else "原文已清理，重建事实时请先核对可用来源"),
                },
                ensure_ascii=False,
            )
        entry = resolution.get("entry")
        if entry is None:
            return tool_error(
                f"记忆 {memory_id} 的并入链过深（{' → '.join(map(str, chain))}），无法解析到存活条目",
                cause=ErrorCause.NOT_FOUND,
                retryable=False,
                hint="请对链上较新的 id 调用",
            )
        result: Dict[str, Any] = {
            "ok": True,
            "status": "active",
            "id": entry.id,
            "type": entry.memory_type.value,
            "content": entry.content,
            "tags": entry.tags,
            "importance": round(entry.importance, 3),
            "source": entry.source,
            "timestamp": entry.timestamp,
            "access_count": entry.access_count,
            "version": entry.version,
            "sensitivity": entry.metadata.get("sensitivity", "normal"),
            "provenance": recall_provenance(entry.metadata, source=entry.source),
        }
        if chain:
            result["redirect_chain"] = chain
            result["note"] = f"#{chain[0]} 已并入本条（合并谱系），本条为其存活条目"
        linked = [i for i in entry.metadata.get("linked_to", []) if isinstance(i, int)]
        if linked:
            result["linked_to"] = linked
        merged_from = [i for i in entry.metadata.get("merged_from", []) if isinstance(i, int)]
        if merged_from:
            result["merged_from"] = merged_from
        if deps.navigation is not None:
            from core.conversation_scope import current_scope
            neighbors = await memory_neighbors(store, entry, current_scope(), limit=2)
            result.update({k: v for k, v in neighbors.items() if v})
        audit = await store.list_audit(memory_id=entry.id, limit=5)
        if audit:
            result["audit"] = [_audit_event_view(event) for event in audit]
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="读取记忆")


async def _resolve_active_for_mutation(
    store: Any,
    memory_id: int,
    action: str,
) -> tuple[Optional[Any], Optional[str]]:
    """变更类操作的 id 预检：仅活跃条目可变更，其余状态返回引导错误。

    被合并的僵尸条目（importance=0 + merged_into）直接改写会让变更落在
    已退出召回的尸体上——引导到存活条目；归档先恢复；墓碑与缺失如实告知。
    """
    resolution = await store.resolve(memory_id)
    status = resolution["status"]
    if status == "active":
        return resolution["entry"], None
    chain = list(resolution.get("chain") or [])
    if status == "merged":
        keep = resolution.get("entry")
        if keep is not None:
            return None, tool_error(
                f"记忆 {memory_id} 已并入 #{keep.id}（合并谱系），本身已退出召回",
                cause=ErrorCause.STATE,
                retryable=False,
                hint=f"请对 #{keep.id} 进行{action}",
            )
        return None, tool_error(
            f"记忆 {memory_id} 的并入链过深（{' → '.join(map(str, chain))}），无法解析",
            cause=ErrorCause.NOT_FOUND,
            retryable=False,
        )
    if status == "archived":
        return None, tool_error(
            f"记忆 {memory_id} 已归档（{resolution['row']['reason']}）",
            cause=ErrorCause.STATE,
            retryable=False,
            hint=f"先 restore_memory 恢复，再进行{action}",
        )
    if status == "tombstone":
        return None, tool_error(
            f"记忆 {memory_id} 已物理删除，仅余梗概",
            cause=ErrorCause.NOT_FOUND,
            retryable=False,
            hint="如需保留内容请基于梗概重新 memorize",
        )
    return None, tool_error(f"记忆 {memory_id} 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "更新指定 ID 的记忆内容、标签或重要性。用于纠正错误记忆、补充细节或调整分类。"
        "建议先用 get_memory 查看当前内容再修改，至少提供 content / tags / importance 之一。"
    ),
)
async def update_memory(
    memory_id: int,
    content: str = "",
    tags: str = "",
    importance: float = -1.0,
    sensitivity: str = "",
    expected_version: int = 0,
) -> str:
    """原地更新一条记忆（保留 id 和创建时间戳）。

    Args:
        memory_id: 要更新的记忆 ID
        content: 新的记忆内容（留空则保持原内容不变）
        tags: 新的标签，逗号分隔（留空则保持原标签不变）
        importance: 新的重要性 0-1（传 -1 则保持原值不变）
        sensitivity: 新的私密度 normal/private/secret（留空则保持原值不变）
        expected_version: get_memory 或 memory_index 返回的 version；不符则拒绝覆盖，0 表示使用本次读取版本
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()

        if expected_version < 0:
            return tool_error("expected_version 不能为负数", cause=ErrorCause.PARAM, retryable=False)
        entry, err = await _resolve_active_for_mutation(deps.store, memory_id, "更新")
        if err:
            return err
        assert entry is not None

        def conflict() -> str:
            return tool_error(
                "记忆已变更或不再存在，本次更新未写入", cause=ErrorCause.STATE, retryable=False,
                hint="先用 get_memory 重读最新内容和 version，重新判断后携带 expected_version 更新",
                id=memory_id,
            )

        if expected_version and expected_version != entry.version:
            return conflict()

        changed: list[str] = []
        content_changed = False
        factual_pin = entry.memory_type is MemoryType.PERMANENT and HUB_TAG not in entry.tags
        gate_note: Optional[Dict[str, Any]] = None

        if content.strip() and content.strip() != entry.content:
            entry.content = content.strip()
            changed.append("content")
            content_changed = True

        if tags.strip():
            new_tags = _normalize_tags(tags)
            # 咨询模式：治理工具保留 AI 主动权，闸门只提示不改写
            gate = await enforce_tag_gate(new_tags, store=deps.store, enforce=False)
            new_tags = gate.tags
            gate_note = gate.summary()
            if (HUB_TAG in entry.tags) != (HUB_TAG in new_tags):
                return tool_error("main:hub 由主标签目录维护，编辑时需保留条目的原有职责",
                                  cause=ErrorCause.PARAM, retryable=False)
            if new_tags != entry.tags:
                entry.tags = new_tags
                changed.append("tags")

        if 0.0 <= importance <= 1.0 and round(importance, 3) != round(entry.importance, 3):
            entry.importance = importance
            changed.append("importance")

        if sensitivity.strip():
            new_sens = sensitivity.strip().lower()
            if new_sens in ("normal", "private", "secret"):
                old_sens = entry.metadata.get("sensitivity", "normal")
                if new_sens != old_sens:
                    if new_sens == "normal":
                        entry.metadata.pop("sensitivity", None)
                    else:
                        entry.metadata["sensitivity"] = new_sens
                    changed.append("sensitivity")

        if not changed:
            return json.dumps({"ok": True, "message": "无变更"}, ensure_ascii=False)

        # 内容变更时清空旧向量，由后台 worker 重新生成
        if content_changed:
            entry.embedding = None
            from core.conversation_scope import current_scope

            entry.metadata = merge_metadata(entry.metadata, note_origin(current_scope()))

        review = await deps.store.review_permanent_claim(entry.content) if content_changed and factual_pin else None
        ok = await deps.store.update(
            entry, clear_embedding=content_changed, actor="tool:update_memory", expected_version=entry.version,
            claim_review=review,
        )
        if not ok:
            return conflict()
        if ok and content_changed:
            wake_embedding_worker()
        return json.dumps(
            {
                "ok": ok,
                "id": memory_id,
                "version": entry.version,
                "changed": changed,
                "content_preview": entry.content[:100],
                "tags": entry.tags,
                "importance": round(entry.importance, 3),
                **({"tag_gate": gate_note} if gate_note else {}),
            },
            ensure_ascii=False,
        )
    except RelationClaimError as exc:
        return tool_error(str(exc), cause=ErrorCause.STATE, retryable=exc.retryable)
    except Exception as e:
        return error_from_exception(e, action="更新记忆")


@deferred_tool(group="memory", tags=["core", "heartbeat"], source="mind.memory")
async def forget(memory_id: int) -> str:
    """遗忘指定 ID 的记忆（软删除：移入归档，不参与召回，可由系统恢复）。

    Args:
        memory_id: 要遗忘的记忆 ID
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        entry, err = await _resolve_active_for_mutation(deps.store, memory_id, "遗忘")
        if err:
            return err
        if entry is not None and HUB_TAG in entry.tags:
            return tool_error(
                "主标签记忆（main:hub）是系统常驻的索引中枢，禁止归档",
                cause=ErrorCause.PERMISSION,
                retryable=False,
                hint="需要更新其内容时，用 memorize 携带 type:permanent + main:hub 标签整段覆写",
            )
        blockers = await deps.store.goal_archive_blockers(memory_id)
        if blockers:
            return tool_error(
                "记忆承载目标或关联仍活动的目标，禁止归档", cause=ErrorCause.STATE, retryable=False,
                hint="先用 get_goal 核实目标；完成或废弃目标经 update_goal/delete_goal 处理，再重新评估关联记忆",
                goal_ids=blockers,
            )
        ok = await deps.store.archive_memory(
            memory_id, reason="manual_forget", actor="tool:forget",
            expected_version=entry.version if entry is not None else None,
        )
        return json.dumps(
            {
                "ok": ok,
                "message": f"记忆 {memory_id} {'已遗忘（归档，可恢复）' if ok else '未归档，已变更、受目标保护或不存在，请重读核实'}",
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="遗忘记忆")


@deferred_tool(
    group="memory",
    tags=["always"],
    source="mind.memory",
    description="把一条已遗忘（归档）的记忆恢复到活跃记忆库，恢复后正常参与召回。"
    "可用 get_goal 返回的归档 memory_id 或 recall 中 kind=archived 的记忆 ID 恢复。",
)
async def restore_memory(memory_id: int) -> str:
    """从归档恢复记忆（向量与访问记录原样回填，无需重新嵌入）。

    Args:
        memory_id: 归档记忆的 ID（recall 返回的 forgotten 列表中 kind=archived 项的 id）
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        ok = await deps.store.restore_memory(memory_id, actor="tool:restore")
        if not ok:
            return tool_error(
                f"归档中不存在记忆 #{memory_id}",
                cause=ErrorCause.NOT_FOUND,
                retryable=False,
                hint="该记忆可能已被恢复，或已超归档保留期被物理删除"
                "（墓碑代表原文已清理，重建事实需要核对可用来源）",
            )
        return json.dumps(
            {
                "ok": True,
                "id": memory_id,
                "action": "restored",
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="恢复记忆")


# ------------------------------------------------------------------
# 跨频道会话管理
# ------------------------------------------------------------------


def _get_sqlite():
    from agent.runtime.singleton import require_runtime

    return require_runtime().data_center.sqlite


def _normalize_scope_id(scope_id: str) -> str:
    """归一化 LLM 传入的 scope_id：裸 id 自动补当前会话的 adapter 前缀。

    scope 新格式为 ``{adapter}:{base_id}``（如 ``qq:123``）。AI 从消息标签
    （``[uid:123]``）取到的往往是裸 id，按新键直接查询会 miss——按当前思维
    会话的 adapter 补全；已带前缀、含 ``#`` 子会话或当前无 scope（心跳/后台）
    时原样返回。
    """
    sid = (scope_id or "").strip()
    if not sid or ":" in sid.split("#", 1)[0]:
        return sid
    adapter = _current_scope_adapter()
    return f"{adapter}:{sid}" if adapter else sid


def _current_scope_adapter() -> str:
    """当前思维会话的频道 adapter（无会话上下文时为空串）。"""
    try:
        from agent.messages import parse_entity_scope
        from core.conversation_scope import current_scope as get_current_scope

        _st, adapter, _base, _sess = parse_entity_scope(get_current_scope())
        return adapter or ""
    except Exception:
        return ""


# ------------------------------------------------------------------
# 记忆统计、深度搜索、合并
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="查看记忆系统统计和健康状态。返回各类型记忆数量、阈值预警、索引状态、"
    "运行指标（召回通道/写入去重累计计数）与近 24h 变更审计等信息。",
)
async def memory_stats() -> str:
    """查看记忆系统统计和健康状态。

    心跳状态区块只注入 AI 可行动项，本工具是遥测明细的唯一查询面。
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        health = await deps.store.get_health_status()
        from . import metrics as memory_metrics

        if memory_metrics.snapshot():
            health["metrics"] = memory_metrics.snapshot()
        audit = await deps.store.get_audit_summary(hours=24)
        if audit:
            health["recent_changes_24h"] = audit
        return json.dumps(health, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="读取记忆统计")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="查看 Cognee 知识图谱记忆后端的安装、可用性、同步积压和失败状态。",
)
async def cognee_status() -> str:
    """查看 Cognee 可选后端状态。"""
    try:
        from .cognee.config import load_cognee_config
        from .cognee.runtime import get_cognee_client, get_cognee_coordinator

        config = load_cognee_config()
        client = get_cognee_client()
        coordinator = get_cognee_coordinator()
        availability = (
            client.availability().model_dump()
            if client
            else {
                "installed": False,
                "enabled": config.enabled,
                "ready": False,
                "version": "",
                "reason": "运行时未初始化",
            }
        )
        sync = (
            (await coordinator.status()).model_dump()
            if coordinator
            else {"enabled": False, "running": False, "pending": 0, "failed": 0, "synced": 0}
        )
        return json.dumps(
            {
                "availability": availability,
                "sync": sync,
                "projection": coordinator.rebuild.state.model_dump(include={"phase", "namespace", "verified", "error"})
                if coordinator and coordinator.rebuild.state
                else None,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="查询 Cognee 状态")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="重试 Cognee 同步队列中已达到失败上限的记忆投影任务。",
)
async def retry_cognee_sync() -> str:
    """重试 Cognee 失败同步项。"""
    try:
        from .cognee.runtime import get_cognee_coordinator

        coordinator = get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        count = await coordinator.retry_failed()
        return json.dumps({"ok": True, "retried": count}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="重试 Cognee 同步")


@deferred_tool(
    group="memory",
    tags=["core"],
    source="mind.memory",
    description="读取最近确认的当前代际 Cognee 数据集及 summary_ready，不等待后台同步。"
    "catalog_ready=false 表示目录尚未初始化，不代表没有数据。用于选择摘要或冲突审查目标；人物/项目筛选用 recall 标签参数。",
)
async def list_cognee_datasets() -> str:
    """列出 Cognee datasets。"""
    try:
        from .cognee.runtime import get_cognee_client

        client = get_cognee_client()
        if not client:
            return _cognee_not_ready()
        from .cognee.fusion import datasets_for_projection

        active = set(datasets_for_projection(client.config, client.projection_namespace))
        catalog = client.dataset_catalog()
        values = catalog["items"]
        items = []
        for value in values:
            name = str(value.get("name", "") if isinstance(value, dict) else getattr(value, "name", ""))
            if name in active:
                dataset_id = str(value.get("id", "") if isinstance(value, dict) else getattr(value, "id", ""))
                items.append(
                    {
                        "id": dataset_id,
                        "name": name,
                        "ready": client.projection_ready,
                        "summary_ready": client.global_context_ready(name),
                    }
                )
        return json.dumps(
            {
                "datasets": items,
                "count": len(items),
                "catalog_ready": catalog["ready"],
                "updating": catalog["busy"],
                "observed_at": catalog["updated_at"],
                "warning": catalog["error"],
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="列出 Cognee 数据集")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="对 list_cognee_datasets 返回的当前数据集进行显式增强：summary 刷新主题摘要以供 recall(depth='overview')；"
    "conflicts 审查相互冲突的事实并保留证据，不自动修改原始记忆。调用模型且可能较慢，普通事实查询无需先运行。",
    timeout=1800.0,
    schema_extra={"action": {"enum": ["summary", "conflicts"]}},
)
async def improve_cognee_dataset(dataset_name: str, action: str = "summary") -> str:
    """增强当前数据集，结果中的阶段状态表示实际完成情况。

    Args:
        dataset_name: list_cognee_datasets 返回的当前代际名称，不传旧代际或猜测名称。
        action: summary 构建摘要；conflicts 审查矛盾，之后结合 recall 与 get_memory 核验来源。
    """
    try:
        from .cognee.runtime import get_cognee_coordinator

        coordinator = get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        if action not in {"summary", "conflicts"}:
            return tool_error(
                "无效增强动作", cause=ErrorCause.PARAM, retryable=False, hint="action 使用 summary 或 conflicts"
            )
        from .cognee.fusion import datasets_for_projection

        if not coordinator.client.projection_ready or dataset_name not in datasets_for_projection(
            coordinator.config, coordinator.client.projection_namespace
        ):
            return tool_error(
                "数据集不是就绪的当前代际",
                cause=ErrorCause.STATE,
                retryable=False,
                hint="先查看 cognee_status 和 list_cognee_datasets",
            )
        result = await coordinator.improve(
            dataset_name, review_conflicts=action == "conflicts", build_global_context_index=action == "summary"
        )
        value = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        return json.dumps({"ok": True, "result": value}, ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="增强 Cognee 数据集")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="压缩 Cognee 向量库存储，回收删除/更新遗留的历史版本占用的磁盘空间。"
    "不影响任何记忆数据（最新版本永远保留）。同步进行中时会排队到空闲窗口执行。",
)
async def compact_cognee_storage() -> str:
    """压缩 Cognee LanceDB 存储，回收磁盘空间。"""
    try:
        from .cognee.runtime import get_cognee_coordinator

        coordinator = get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        result = await coordinator.request_compact()
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="压缩 Cognee 存储")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="分页深度搜索所有记忆，支持按类型过滤。用于整理和合并记忆时分批查看所有记忆。",
)
async def memory_deep_search(page: int = 1, page_size: int = 20, memory_type: str = "") -> str:
    """分页深度搜索所有记忆。

    Args:
        page: 页码，从 1 开始
        page_size: 每页数量，默认 20
        memory_type: 可选类型过滤：episodic/semantic/entity/reflection/permanent
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()
        mt = None
        if memory_type:
            try:
                mt = MemoryType(memory_type)
            except ValueError:
                log("memory_deep_search 异常已忽略", "DEBUG")
        result = await deps.store.list_paginated(page=page, page_size=page_size, memory_type=mt)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="深度搜索记忆")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="将多条记忆合并为一条。旧记忆不会删除但会被标记为低优先级。用于整理和压缩过多的同类记忆。",
)
async def merge_memories(memory_ids: str, merged_content: str) -> str:
    """将多条记忆合并为一条（有效分最高者原地存活，其余并入并保留重定向）。

    Args:
        memory_ids: 要合并的记忆 ID 列表，逗号分隔（如 1,5,12）
        merged_content: 合并后的内容（综合多条记忆的精华）
    """
    try:
        deps = _deps()
        if deps is None:
            return _store_not_ready()

        ids = []
        for s in memory_ids.split(","):
            s = s.strip()
            if s.isdigit():
                ids.append(int(s))
        if len(ids) < 2:
            return tool_error("至少需要 2 条记忆才能合并", cause=ErrorCause.PARAM, retryable=False)
        if not merged_content.strip():
            return tool_error("合并内容不能为空", cause=ErrorCause.PARAM, retryable=False)

        keep_id = await deps.store.merge_memories(ids, merged_content, actor="tool:merge")
        if not keep_id:
            return tool_error(
                "合并失败：可合并的记忆不足（不存在，或为永久记忆/画像/规划等系统独占条目）",
                cause=ErrorCause.NOT_FOUND,
                retryable=False,
                hint="先用 get_memory 确认要合并的记忆状态；系统独占条目不参与合并",
            )

        wake_embedding_worker()

        return json.dumps(
            {
                "ok": True,
                "keep_id": keep_id,
                "merged_from": [i for i in ids if i != keep_id],
                "message": f"已合并为一条（存活 id={keep_id}，其余 id 已重定向到本条）",
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="合并记忆")


# ------------------------------------------------------------------
# 心跳日志
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["heartbeat"],
    source="mind.heartbeat",
    description="将已执行的任务、维护处置或明确要求留档的结果简记入心跳日志。只读回顾直接答复。",
)
async def log_to_heartbeat(content: str) -> str:
    """将一条记录写入心跳工作日志。

    Args:
        content: 日志内容（简要总结，一两句话）
    """
    try:
        from agent.heartbeat.log import append_entry

        append_entry(content)
        return json.dumps({"ok": True, "message": "已写入心跳日志"}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="写入心跳日志")


@deferred_tool(
    group="memory",
    tags=["heartbeat"],
    source="mind.heartbeat",
    description=(
        "读取最近的心跳工作日志（自己在心跳/任务中经 log_to_heartbeat 记录的操作总结，"
        "以及系统维护摘要）。回顾近期自主工作、核实某任务是否真的做过时使用。"
    ),
)
async def get_heartbeat_log(count: int = 3) -> str:
    """读取最近 N 条心跳日志块（新→旧原文）。

    Args:
        count: 读取的日志块数（1-20，默认 3；每块对应一次心跳周期）
    """
    try:
        from agent.heartbeat.log import load_recent

        entries = max(1, min(20, int(count)))
        text = load_recent(entries)
        if not text.strip():
            return json.dumps(
                {
                    "ok": True,
                    "count": 0,
                    "log": "",
                    "message": "暂无心跳日志（尚无心跳周期或日志已被裁剪）",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "ok": True,
                "count": entries,
                "log": text[-8000:],  # 超长截尾保最近条目
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="读取心跳日志")


# ------------------------------------------------------------------
# 任务执行
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "列出所有可执行的任务（含每个任务最近一次执行概况：时间/时长/状态/触发来源）。"
        "任务是预定义的流程化工作，可按名称触发执行；需要历次执行明细用 task_history。"
    ),
)
async def list_tasks() -> str:
    """列出所有可执行的任务。"""
    try:
        from agent.runtime.singleton import require_runtime

        engine = require_runtime().mind.heartbeat_engine
        tasks = engine.task_registry.list_info()
        from agent.task.history import get_summary

        summary = await asyncio.to_thread(get_summary)
        for item in tasks:
            last = summary.get(str(item.get("name") or ""))
            if last is not None:
                item["last_run"] = _with_readable_time(last)
        return json.dumps({"total": len(tasks), "tasks": tasks}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出任务")


def _with_readable_time(record: Dict[str, Any]) -> Dict[str, Any]:
    """执行概况副本附可读时间文本（epoch 保留，模型直接读文本）。"""
    import time as _time

    readable = dict(record)
    started_at = float(record.get("started_at") or 0.0)
    if started_at > 0:
        readable["started_at_text"] = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(started_at))
    return readable


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.task",
    description=(
        "查看指定任务最近几次的执行记录（每次的开始时间/耗时/状态/触发来源/"
        "产物版本/已确认的送达回执/错误）。核对产物是否改写或通知是否送达时先查此处。"
    ),
)
async def task_history(task_name: str) -> str:
    """查看任务执行历史（新→旧）。

    Args:
        task_name: 任务名称（通过 list_tasks 获取）
    """
    try:
        from agent.artifacts import describe_artifacts, history_for_scope
        from agent.task.history import get_history
        from core.conversation_scope import current_scope

        rows = await asyncio.to_thread(get_history, task_name, with_ids=True)
        records = [history_for_scope(row, current_scope()) for row in rows]
        await asyncio.to_thread(describe_artifacts, records)
        if not records:
            return json.dumps(
                {
                    "ok": True,
                    "task": task_name,
                    "count": 0,
                    "records": [],
                    "message": "该任务暂无执行记录（可能从未执行过，或记录已被任务删除清理）",
                },
                ensure_ascii=False,
            )
        rendered = []
        for rec in records:
            from agent.task.history import format_duration_ms

            item = _with_readable_time(rec)
            if record_id := item.pop("record_id", ""):
                item["reference"] = Reference("task", (task_name, record_id)).key
            item["duration_text"] = format_duration_ms(int(rec.get("duration_ms") or 0))
            rendered.append(item)
        return json.dumps(
            {
                "ok": True,
                "task": task_name,
                "count": len(rendered),
                "records": rendered,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="查询任务执行历史")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "按名称执行指定任务。任务在后台异步执行，可通过 list_tasks 查看可用任务。"
        "任务执行期间会调用工具完成具体工作（如整理画像、清理记忆等）。"
    ),
)
async def execute_task(task_name: str) -> str:
    """按名称执行指定任务（后台异步，立即返回受理结果）。

    Args:
        task_name: 任务名称（通过 list_tasks 获取）
    """
    try:
        from agent.runtime.singleton import require_runtime

        engine = require_runtime().mind.heartbeat_engine
        ok, message = engine.start_task_background(task_name)
        return json.dumps({"ok": ok, "task": task_name, "message": message}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="执行任务")


# ------------------------------------------------------------------
# 实体画像管理
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "列出所有已知的实体画像（用户/群组）。"
        "返回每个实体的 scope、对话次数、画像摘要和跨平台关联信息。"
        "linked_to 非空表示该实体是别名，画像存储在 linked_to 指向的主身份上。"
    ),
)
async def list_entity_profiles() -> str:
    """列出所有已知的实体画像摘要（含跨平台关联信息）。"""
    try:
        sqlite = _get_sqlite()
        profiles = await sqlite.list_entity_profiles()
        all_aliases = await sqlite.list_aliases()

        alias_map: dict[str, str] = {}
        primary_aliases: dict[str, list[str]] = {}
        for a in all_aliases:
            src = f"{a['scope_type']}:{a['scope_id']}"
            dst = f"{a['primary_scope_type']}:{a['primary_scope_id']}"
            alias_map[src] = dst
            primary_aliases.setdefault(dst, []).append(src)

        items = []
        for p in profiles:
            personality = p.get("personality") or ""
            scope = f"{p['scope_type']}:{p['scope_id']}"
            item: dict = {
                "scope": scope,
                "conv_num": p.get("conv_num", 0),
                "conv_update_num": p.get("conv_update_num", 0),
                "preview": personality[:120] + ("..." if len(personality) > 120 else ""),
            }
            if scope in alias_map:
                item["linked_to"] = alias_map[scope]
            if scope in primary_aliases:
                item["aliases"] = primary_aliases[scope]
            items.append(item)
        return json.dumps({"total": len(items), "profiles": items}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出实体画像")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "查看指定实体的完整画像内容（自动解析跨平台关联）。先用 list_entity_profiles 获取可用的 scope_type/scope_id。"
    ),
)
async def get_entity_profile(scope_type: str, scope_id: str) -> str:
    """查看指定实体的完整画像内容。

    Args:
        scope_type: 范围类型（user/group/agent）；自画像用 agent + self
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
    """
    try:
        sqlite = _get_sqlite()
        scope_id = scope_id if scope_type == "agent" else _normalize_scope_id(scope_id)
        primary = await sqlite.resolve_alias(scope_type, scope_id)
        p_type, p_id = primary if primary else (scope_type, scope_id)

        from agent.storage.profile_store import profile_revision

        data = await sqlite.get_entity_personality(scope_type=p_type, scope_id=p_id) or {}
        content = str(data.get("personality") or "")
        from agent.messages import build_entity_scope
        identity = "agent:self" if p_type == "agent" else build_entity_scope(p_type, "", p_id)
        result: dict = {
            "reference": Reference("profile", (identity,)).key,
            "scope": f"{p_type}:{p_id}", "personality": content,
            "revision": profile_revision(p_type, p_id, content),
            "conv_num": data.get("conv_num", 0), "conv_update_num": data.get("conv_update_num", 0),
        }
        if primary:
            result["queried_as"] = f"{scope_type}:{scope_id}"
        aliases = await sqlite.get_aliases_for_primary(p_type, p_id)
        if aliases:
            result["aliases"] = [f"{a['scope_type']}:{a['scope_id']}" for a in aliases]
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="读取实体画像")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "删除指定实体的画像。用于清理无意义或不再需要的实体画像（如临时用户、测试数据等）。"
        "删除前必须先用 get_entity_profile 读取内容和 revision。"
    ),
)
async def delete_entity_profile(scope_type: str, scope_id: str, revision: str) -> str:
    """删除指定实体的画像。

    Args:
        revision: get_entity_profile 返回的编辑基线
        scope_type: 范围类型（user/group/agent）；自画像用 agent + self
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
    """
    try:
        from agent.memory.profiles import ProfileWriter
        from agent.runtime.singleton import require_runtime

        rt = require_runtime()
        writer = ProfileWriter(rt.data_center.everything_data, rt.memory_store)
        result = await writer.write(scope_type, scope_id if scope_type == "agent" else _normalize_scope_id(scope_id), "",
                                    expected_revision=revision, actor="tool:entity_profile", delete=True)
        return json.dumps({"ok": True, "synced": result.synced,
                           "operation_id": result.operation_id}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="删除实体画像")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "更新指定实体的画像内容（自动解析跨平台关联，写入主身份）。"
        "必须先用 get_entity_profile 读取当前画像和 revision，在此基础上修订；冲突时重读。"
        "支持 user/group 和自画像 agent:self；修订由 AI 决定，请提供事实依据，不把运行日志写成人格。"
    ),
)
async def update_entity_profile(
    scope_type: str, scope_id: str, personality: str, revision: str, reason: str = "",
) -> str:
    """更新指定实体的画像内容。

    Args:
        reason: 本次修订的依据和理由
        revision: get_entity_profile 返回的编辑基线
        scope_type: 范围类型（user/group/agent）；自画像用 agent + self
        scope_id: 用户 ID 或群组 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
        personality: 新的画像内容（Markdown 格式的结构化描述）
    """
    try:
        if not personality.strip():
            return tool_error("画像内容不能为空", cause=ErrorCause.PARAM, retryable=False)

        from agent.memory.profiles import ProfileWriter
        from agent.runtime.singleton import require_runtime

        rt = require_runtime()
        result = await ProfileWriter(rt.data_center.everything_data, rt.memory_store).write(
            scope_type, scope_id if scope_type == "agent" else _normalize_scope_id(scope_id), personality, expected_revision=revision,
            actor="tool:entity_profile", reason=reason,
        )
        return json.dumps({"ok": True, "changed": result.changed, "synced": result.synced,
                           "revision": result.revision, "operation_id": result.operation_id}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="更新实体画像")


# ------------------------------------------------------------------
# 跨平台实体关联
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "将两个不同平台的实体关联为同一个人/群组。"
        "source 将成为 target 的别名，画像共享 target 的内容。"
        "关联后两个身份的对话记录保持独立，但画像分析会合并所有对话。"
        "建议关联后用 update_entity_profile 合并两方的画像内容。"
    ),
)
async def link_entity(
    source_scope_type: str,
    source_scope_id: str,
    target_scope_type: str,
    target_scope_id: str,
) -> str:
    """将 source 实体关联到 target（target 成为主身份）。

    Args:
        source_scope_type: 源实体类型（user 或 group）
        source_scope_id: 源实体 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
        target_scope_type: 目标实体类型（user 或 group）
        target_scope_id: 目标实体 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
    """
    try:
        if source_scope_type == target_scope_type and source_scope_id == target_scope_id:
            return tool_error("不能将实体关联到自身", cause=ErrorCause.PARAM, retryable=False)

        sqlite = _get_sqlite()
        source_scope_id = _normalize_scope_id(source_scope_id)
        target_scope_id = _normalize_scope_id(target_scope_id)

        # 追踪 target 的最终 primary（避免链式别名）
        target_primary = await sqlite.resolve_alias(target_scope_type, target_scope_id)
        final_type, final_id = target_primary if target_primary else (target_scope_type, target_scope_id)

        # 检查 source 是否已有不同的 primary
        existing = await sqlite.resolve_alias(source_scope_type, source_scope_id)
        if existing and (existing[0] != final_type or existing[1] != final_id):
            return tool_error(
                f"{source_scope_type}:{source_scope_id} 已关联到 {existing[0]}:{existing[1]}，需先 unlink_entity 解除",
                cause=ErrorCause.STATE,
                retryable=False,
            )

        await sqlite.set_alias(
            scope_type=source_scope_type,
            scope_id=source_scope_id,
            primary_scope_type=final_type,
            primary_scope_id=final_id,
        )
        from .graph.tools import invalidate_alias_cache

        invalidate_alias_cache()

        return json.dumps(
            {
                "ok": True,
                "message": (f"已将 {source_scope_type}:{source_scope_id} 关联到 {final_type}:{final_id}"),
                "source": f"{source_scope_type}:{source_scope_id}",
                "primary": f"{final_type}:{final_id}",
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="关联实体")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "解除一个实体的跨平台关联，使其恢复为独立实体。解除后该实体将拥有独立的画像（可选择复制当前主身份的画像）。"
    ),
)
async def unlink_entity(scope_type: str, scope_id: str, copy_profile: bool = True) -> str:
    """解除实体的跨平台关联。

    Args:
        scope_type: 实体类型（user 或 group）
        scope_id: 实体 ID（格式 ``{频道}:{id}``，如 qq:123；传裸 id 时按当前会话频道解析）
        copy_profile: 是否将当前主身份的画像复制一份给自己（默认 True）
    """
    try:
        sqlite = _get_sqlite()
        scope_id = _normalize_scope_id(scope_id)
        primary = await sqlite.resolve_alias(scope_type, scope_id)
        if not primary:
            return tool_error(
                f"{scope_type}:{scope_id} 没有关联关系",
                cause=ErrorCause.NOT_FOUND,
                retryable=False,
            )

        # 复制 primary 的画像到自己名下
        if copy_profile:
            primary_data = await sqlite.get_entity_personality(
                scope_type=primary[0],
                scope_id=primary[1],
            )
            if primary_data and primary_data.get("personality"):
                await sqlite.set_entity_personality(
                    scope_type=scope_type,
                    scope_id=scope_id,
                    personality=primary_data["personality"],
                )

        removed = await sqlite.remove_alias(scope_type=scope_type, scope_id=scope_id)
        if not removed:
            return tool_error("解除关联失败", cause=ErrorCause.INTERNAL)
        from .graph.tools import invalidate_alias_cache

        invalidate_alias_cache()

        return json.dumps(
            {
                "ok": True,
                "message": (f"已解除 {scope_type}:{scope_id} 与 {primary[0]}:{primary[1]} 的关联"),
                "copied_profile": copy_profile,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="解除实体关联")


# ------------------------------------------------------------------
# 工具错误查询
# ------------------------------------------------------------------


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="查询工具调用错误历史，用于反思和总结经验。空 tool_name 返回所有工具的错误统计。",
)
async def recall_tool_errors(tool_name: str = "", limit: int = 20) -> str:
    """查询工具调用错误历史。

    Args:
        tool_name: 工具名称，空则返回所有工具的错误统计摘要
        limit: 返回条数上限，默认 20
    """
    deps = _deps()
    if deps is None:
        return _store_not_ready()
    try:
        limit = int(limit)
        if not tool_name:
            stats = await deps.store.get_tool_error_stats()
            return json.dumps({"stats": stats}, ensure_ascii=False)
        errors = await deps.store.get_tool_errors(tool_name=tool_name, limit=limit)
        return json.dumps(
            {
                "tool_name": tool_name,
                "count": len(errors),
                "errors": errors,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="查询工具错误历史")
