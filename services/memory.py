"""记忆管理服务 -- STM/LTM/Conv/Entity/Notes/FileIndex 六个子域的增删改查。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from difflib import unified_diff
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Literal, Optional
from uuid import uuid4

from agent.memory.memory_types import GOAL_SOURCE, MemorySearchResult
from agent.memory.note_references import file_reference
from agent.memory.notes import NoteConflict as NoteConflict
from agent.memory.profiles import ProfileWriter
from agent.memory.provenance import visible_provenance
from agent.memory.store.merge import MergeConflict as MergeConflict
from agent.memory.store.merge import MergeRejected as MergeRejected
from agent.memory.topic_conclusions import mask_conclusions, read_topic_evidence
from agent.planning import goals as goal_ops
from agent.planning.goals import GoalConflict as GoalConflict
from agent.planning.goals import GoalVersionRequired as GoalVersionRequired
from agent.storage.profile_store import ProfileConflict as ProfileConflict
from core.async_helper import finish_owned
from core.file_utils import atomic_binary_writer
from core.log import log
from core.tags import strip_message_meta_tags
from core.text_passage import select_passage
from services._runtime import require_runtime
from services.file_references import message_uploads
from services.workspace_context import strip_workspace_context

_DOC_PREFIX = "uploads/docs/"
_DOC_MAX_SIZE = 20 * 1024 * 1024


class _DocumentSizeError(ValueError):
    """上传内容为空或超过索引容量。"""


def _write_document(dest: Path, source: BinaryIO) -> int:
    """分块校验并原子发布，返回实际字节数。"""
    size = 0
    with atomic_binary_writer(dest) as out:
        while chunk := source.read(256 * 1024):
            size += len(chunk)
            if size > _DOC_MAX_SIZE:
                raise _DocumentSizeError("文件超过 20MB 上限")
            out.write(chunk)
        if not size:
            raise _DocumentSizeError("文件内容为空")
    return size


def _parse_memory_type(type_str: Optional[str]):
    """解析 MemoryType 字符串，无效时返回 None。"""
    if not type_str:
        return None
    from agent.memory.memory_types import MemoryType
    try:
        return MemoryType(type_str)
    except ValueError:
        return None


def _hit_fields(result: MemorySearchResult) -> dict[str, Any]:
    return {
        "id": result.id, "score": round(result.score, 3),
        "source": result.source,
        "tags": result.tags, "path": result.path, "dataset": result.dataset_name,
        "provenance": {**result.provenance, "origins": [], **visible_provenance(result.provenance)},
    }


def _search_hit(result: MemorySearchResult, query: str) -> dict[str, Any]:
    passage = (result.display_passage(300) if result.snippet_span
               else select_passage(result.snippet, (query,), max_chars=300))
    hit = _hit_fields(result)
    hit["memory_type"] = result.memory_type or ""
    hit["snippet"] = passage.text
    if ref := result.memory_reference():
        hit["reference"] = ref
    if result.source == "file" and result.start_line > 0:
        hit["start_line"], hit["end_line"] = result.display_lines(passage)
    if result.version is not None:
        hit["version"] = result.version
    if result.merge_blocked:
        hit["merge_blocked"] = True
    return hit


def _diagnostic_hit(result: MemorySearchResult) -> dict[str, Any]:
    passage = result.display_passage(500)
    hit = _hit_fields(result)
    hit["content"] = passage.text
    hit["start_line"], hit["end_line"] = result.display_lines(passage)
    hit["type"] = result.memory_type or ""
    hit["timestamp"] = result.timestamp
    hit["sensitivity"] = result.sensitivity
    if ref := result.memory_reference():
        hit["memory_ref"] = ref
    return hit


class MemoryService:

    # ==================================================================
    # 短期记忆（PFC temporary）
    # ==================================================================

    def list_stm(self) -> List[Dict[str, Any]]:
        """返回 PFC 中的短期记忆列表。"""
        rt = require_runtime()
        return list(rt.pfc.temporary)

    def delete_stm(self, index: int) -> bool:
        rt = require_runtime()
        return rt.pfc.delete_temporary(index)

    def clear_stm(self) -> int:
        rt = require_runtime()
        return rt.pfc.clear_temporary()

    def get_pending_status(self) -> List[Dict[str, Any]]:
        """获取 PFC 的队列状态信息（待处理消息、通用任务等）。"""
        rt = require_runtime()
        pfc = rt.pfc
        result: List[Dict[str, Any]] = []

        for scope, (preview, adapter_key) in pfc.get_pending_message_previews().items():
            result.append({
                "role": "pending",
                "content": f"[待处理消息: {scope}] {preview}" + (f" [{adapter_key}]" if adapter_key else ""),
            })

        for task in pfc.peek_general_tasks():
            result.append({
                "role": "task",
                "content": f"[任务: {task.task_type.value}] {task.scope}: {task.preview}",
            })

        if pfc.pending_analysis and not pfc.pending_analysis.is_empty():
            result.append({
                "role": "analysis",
                "content": f"[待分析实体] {len(pfc.pending_analysis)} 个",
            })

        return result

    # ==================================================================
    # 长期记忆（MemoryStore）
    # ==================================================================

    async def list_ltm(
        self, memory_type: Optional[str] = None, limit: int = 200,
    ) -> List[Dict[str, Any]]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return []
        return await store.list_all_with_id(
            memory_type=_parse_memory_type(memory_type), limit=limit,
        )

    async def get_ltm(self, mem_id: int, *, edit: bool = False) -> Optional[Dict[str, Any]]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return None
        entry = await store.get(mem_id, with_embedding=not edit)
        if entry is None or (edit and entry.metadata.get("merged_into")):
            return None
        fields = {"id", "memory_type", "content", "importance", "tags", "version"} if edit else None
        return entry.model_dump(mode="json", include=fields)

    async def read_source(self, mem_id: int) -> dict[str, Any] | None:
        """按 Agent 的 mem:ID 规则回读出处，只投影页面需要的字段。"""
        store = require_runtime().memory_store
        if store is None:
            raise RuntimeError("记忆系统未初始化")
        resolution = await store.resolve(mem_id, with_embedding=False)
        status = resolution["status"]
        if status == "missing":
            return None
        result: dict[str, Any] = {"status": status}
        if status == "active":
            entry = resolution["entry"]
            from agent.memory.navigation import memory_neighbors
            neighbors = await memory_neighbors(store, entry, "", limit=8)
            result.update({key: value for key, value in neighbors.items() if value})
            result.update(reference=f"mem:{entry.id}", content=entry.content, tags=entry.tags, version=entry.version,
                          timestamp=entry.timestamp, provenance=visible_provenance(entry.metadata), merge_blocked=entry.merge_blocked,
                          sensitivity=entry.metadata.get("sensitivity", "normal"))
        elif status == "archived":
            row = resolution["row"]
            result.update(reference=f"mem:{row['id']}", content=row["content"], tags=row["tags"],
                          timestamp=row["timestamp"], provenance=visible_provenance(row["metadata"]),
                          sensitivity=row["metadata"].get("sensitivity", "normal"))
        elif status == "tombstone":
            row = resolution["row"]
            result.update(reference=f"mem:{row['memory_id']}", gist=row.get("gist"), gist_withheld=row.get("gist_withheld", False))
            if row["redirect_to"]:
                result["redirect_ref"] = f"mem:{row['redirect_to']}"
        return result

    async def delete_ltm(self, mem_id: int, *, expected_version: int | None = None) -> bool:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return False
        entry = await store.get(mem_id)
        if entry is None:
            return False
        if entry.source == GOAL_SOURCE:
            from agent.planning.tracker import remove_goal

            return await remove_goal(entry, store=store, actor="web", expected_version=expected_version)
        deleted = await store.delete(mem_id, actor="web", expected_version=expected_version)
        if not deleted and expected_version is not None:
            raise GoalConflict("记忆已变化，请重新读取后决定是否删除")
        return deleted

    async def update_ltm(
        self, mem_id: int, content: str, importance: float = 0.5, tags: Optional[List[str]] = None,
        *, expected_version: int,
    ) -> int | None:
        """返回写入事务确认的版本。正文和属性均未变化时版本保持不变。"""
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return None
        entry = await store.get(mem_id, with_embedding=False)
        if not entry or entry.metadata.get("merged_into"):
            return None
        entry.content = content
        entry.importance = importance
        if tags is not None:
            entry.tags = tags
        if not await store.update(entry, actor="web", expected_version=expected_version):
            raise ProfileConflict("记忆已变化，请重新读取后修改")
        return entry.version

    async def memory_timeline(self, memory_id: int = 0, before_id: int = 0, limit: int = 30) -> dict[str, Any]:
        store = require_runtime().memory_store
        items = await store.list_audit(memory_id, limit + 1, before_id=before_id) if store else []
        from core.config import get_config_int
        return {"items": items[:limit], "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
                "retention_days": get_config_int("memory_audit_retention_days", 30)}

    async def apply_ltm_evidence(self, mem_id: int, signal: str) -> Optional[Dict[str, Any]]:
        """对一条反思施加用户证据信号（确认/反驳）——反馈回路的人审入口。

        仅作用于反思条目（证据数学只驱动反思生命周期，给普通记忆加证据
        没有消费者）。返回 {ok, score}；记忆不存在返回 None。信号同时写进
        lifecycle.feedback（防随后的 auto_capture 分类重复回流）。
        """
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return None
        entry = await store.get(mem_id)
        if not entry:
            return None
        from agent.memory import evidence
        from agent.memory.reflection_lifecycle import (
            REFLECTION_TAG,
            record_user_feedback,
        )
        if signal not in ("confirm", "dispute"):
            raise ValueError("signal 仅支持 confirm / dispute")
        if REFLECTION_TAG not in (entry.tags or []):
            raise ValueError("证据信号仅作用于反思条目")
        record_user_feedback(entry, "confirmed" if signal == "confirm" else "denied")
        if not await store.update(entry, actor="web:evidence", expected_version=entry.version):
            raise ProfileConflict("反思已变化，请重新读取后反馈")
        return {"ok": True, "score": round(evidence.evidence_score(entry), 3)}

    async def create_ltm(
        self, content: str, memory_type: str = "semantic", importance: float = 0.5, tags: Optional[List[str]] = None,
    ) -> int | None:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return None
        from agent.memory.memory_types import MemoryEntry, MemoryType
        mt = _parse_memory_type(memory_type) or MemoryType.SEMANTIC
        entry = MemoryEntry(content=content, memory_type=mt, importance=importance, source="webui", tags=tags or [])
        return await store.add(entry, actor="web")

    async def clear_ltm(self, memory_type: Optional[str] = None) -> int:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return 0
        return await store.clear(_parse_memory_type(memory_type))

    async def list_ltm_paginated(
        self, page: int = 1, page_size: int = 50, memory_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"items": [], "total": 0, "page": 1, "page_size": page_size, "pages": 0}
        return await store.list_paginated(
            page=page, page_size=page_size,
            memory_type=_parse_memory_type(memory_type),
        )

    async def get_ltm_stats(self) -> Dict[str, Any]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"type_counts": {}, "total": 0}
        type_counts = await store.get_type_counts()
        total = sum(type_counts.values())
        return {"type_counts": type_counts, "total": total}

    async def search_ltm(self, query: str, tags: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return []
        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
        query_vec = None
        if rt.embedder:
            query_vec = await rt.embedder.embed_query(query)
        from agent.memory.cognee.config import load_cognee_config
        from agent.memory.cognee.fusion import federated_search
        from agent.memory.cognee.runtime import get_cognee_client
        cognee_config = load_cognee_config()
        results = await federated_search(
            store.search_unified(
                query=query,
                query_vec=query_vec,
                query_tags=tag_list,
                limit=limit * cognee_config.recall_pool_multiplier,
            ),
            query=query,
            client=get_cognee_client(),
            config=cognee_config,
            limit=limit,
            query_tags=tag_list,
            resolve_sources=store.resolve_memory_references,
        )
        return [_search_hit(result, query) for result in results]

    def get_probe_status(self) -> Dict[str, Any]:
        """异步深探观测面：开关/计数器/各 scope 渲染状态（诊断注入是否发生）。"""
        from agent.memory import metrics as memory_metrics
        from agent.memory.probe import deep_probe_hub
        from core.config import get_config_bool

        counters = {
            key: value for key, value in memory_metrics.snapshot().items()
            if key.startswith("probe.")
        }
        return {
            "enabled": get_config_bool("memory_probe_enabled", True),
            "inject_enabled": get_config_bool("memory_probe_inject", True),
            "counters": counters,
            "scopes": deep_probe_hub.snapshot(),
        }

    async def recall_test(
        self,
        query: str,
        *,
        depth: str = "shallow",
        tags: Optional[List[str]] = None,
        entity_scope: str = "",
        limit: int = 8,
        search_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """召回测试（记忆/cognee 界面诊断面板）：与真实召回同管线的无副作用执行。

        编排在 agent 层（retriever.diagnostic_recall）：检索规划 → 多计划查询
        联邦检索 → 共识融合 → 关系/遗忘层；不记访问、不触发异步深探。
        本方法只做 API 响应形状的映射。
        """
        rt = require_runtime()
        retriever = rt.retriever
        if retriever is None or rt.memory_store is None:
            return {"error": "记忆系统未初始化"}

        outcome = await retriever.diagnostic_recall(
            query,
            tag_list=tags,
            entity_scope=entity_scope,
            limit=limit,
            deep=depth.strip().lower() in {"deep", "overview"},
            overview=depth.strip().lower() == "overview",
            search_types=search_types,
        )

        cognee_config = outcome["cognee_config"]
        deep = outcome["deep"]
        return {
            "plan": outcome["plan"].model_dump(),
            "depth": "overview" if depth == "overview" else "deep" if deep else "shallow",
            "cognee": {
                "enabled": cognee_config.enabled,
                "recall_enabled": cognee_config.recall_enabled,
                "datasets": outcome["datasets"],
                "search_types": (cognee_config.deep_search_types if deep else cognee_config.search_types),
            },
            "items": [_diagnostic_hit(result) for result in outcome["results"]],
            "relations": outcome["relations"],
            "forgotten": outcome["forgotten"],
            "timings": outcome["timings"],
        }

    async def merge_ltm(self, ids: list[int], content: str, expected_versions: dict[int, int]) -> dict[str, Any]:
        from agent.memory.embedding import wake_embedding_worker

        store = require_runtime().memory_store
        if not store:
            raise RuntimeError("记忆系统未初始化")
        receipt = await store.merge_with_receipt(ids, content, actor="web", expected_versions=expected_versions)
        if receipt is None:
            raise MergeRejected("至少需要两条有效记忆才能合并")
        wake_embedding_worker()
        return {"ok": True, "keep_id": receipt.keep_id, "merged_from": list(receipt.merged_from)}

    # ==================================================================
    # 会话记录
    # ==================================================================

    async def list_conv_scopes(
        self, keyword: str = "", limit: int | None = None, offset: int = 0,
    ) -> List[Dict[str, Any]]:
        rt = require_runtime()
        keyword = keyword.strip()
        needle = keyword.casefold()
        scopes = await rt.data_center.sqlite.list_conversation_scopes(keyword=keyword, limit=limit, offset=offset)
        for scope in scopes:
            if "preview" in scope:
                raw = scope["preview"]
                preview = strip_message_meta_tags(raw, prefix_only=True).strip()
                scope["preview"] = raw if needle and needle in raw.casefold() and needle not in preview.casefold() else preview
        return scopes

    async def list_conv_messages(
        self, scope_type: str, scope_id: str, limit: int = 200,
        before_id: Optional[int] = None,
        ts_from: Optional[float] = None,
        ts_to: Optional[float] = None,
        *, keyword: str = "", before_ts_ns: int | None = None, ts_until: int | None = None,
    ) -> List[Dict[str, Any]]:
        rt = require_runtime()
        upper_ns = int(ts_to * 1e9) if ts_to is not None else None
        if ts_until is not None:
            last_ns = ts_until * 1_000_000_000 - 1
            upper_ns = last_ns if upper_ns is None else min(upper_ns, last_ns)
        rows = await rt.data_center.sqlite.fetch_conversation_with_id(
            scope_type=scope_type, scope_id=scope_id, limit=limit,
            keyword=keyword.strip(), before_id=before_id, before_ts_ns=before_ts_ns,
            ts_from_ns=int(ts_from * 1e9) if ts_from is not None else None,
            ts_to_ns=upper_ns,
        )
        return self._format_conv_messages(rows)

    async def conv_context(self, scope_type: str, scope_id: str, row_id: int) -> list[dict[str, Any]]:
        rows = await require_runtime().data_center.sqlite.fetch_conversation_around(
            scope_type=scope_type, scope_id=scope_id, center_id=row_id,
        )
        return self._format_conv_messages(rows)

    @staticmethod
    def _format_conv_messages(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for row in rows:
            # JSON 数字在浏览器中无法无损表示纳秒游标；原时间字段仍供展示和旧调用方使用。
            row["cursor_ts"] = str(row["ts_ns"])
            content = row["content"]
            display = strip_workspace_context(strip_message_meta_tags(content, prefix_only=True))
            if display != content:
                row["display_content"] = display
            if uploads := message_uploads(display):
                row["uploads"] = uploads
        return rows

    async def delete_conv(self, row_id: int) -> None:
        rt = require_runtime()
        await rt.data_center.sqlite.delete_conversation_by_id(row_id)

    async def clear_conv(self, scope_type: str, scope_id: str) -> int:
        rt = require_runtime()
        return await rt.data_center.sqlite.clear_conversation(
            scope_type=scope_type, scope_id=scope_id,
        )

    # ==================================================================
    # 实体画像
    # ==================================================================

    async def list_entities(self) -> List[Dict[str, Any]]:
        rt = require_runtime()
        writer = ProfileWriter(rt.data_center.everything_data, rt.memory_store)
        items = await rt.data_center.sqlite.list_entity_profiles()
        for item in items:
            current = await writer.read(item["scope_type"], item["scope_id"])
            item.update(personality=current["personality"], revision=current["revision"])
        return items

    async def save_entity(
        self, scope_type: str, scope_id: str, personality: str, revision: str,
    ) -> dict[str, Any]:
        rt = require_runtime()
        result = await ProfileWriter(rt.data_center.everything_data, rt.memory_store).write(
            scope_type, scope_id, personality, expected_revision=revision, actor="web", reason="手动修订画像",
        )
        return asdict(result)

    async def delete_entity(self, scope_type: str, scope_id: str, revision: str) -> dict[str, Any]:
        rt = require_runtime()
        result = await ProfileWriter(rt.data_center.everything_data, rt.memory_store).write(
            scope_type, scope_id, "", expected_revision=revision, actor="web", delete=True,
        )
        return asdict(result)

    async def profile_timeline(
        self, scope_type: str = "", scope_id: str = "", before_id: int = 0, limit: int = 30,
    ) -> dict[str, Any]:
        rt = require_runtime()
        if scope_type:
            current = await ProfileWriter(rt.data_center.everything_data, rt.memory_store).read(scope_type, scope_id)
            scope_type, scope_id = current["scope_type"], current["scope_id"]
        items = await rt.data_center.sqlite.profiles.timeline(
            scope_type=scope_type, scope_id=scope_id, before_id=before_id, limit=limit + 1,
        )
        return {"items": [item.summary() for item in items[:limit]],
                "next_cursor": items[limit - 1].id if len(items) > limit else None}

    async def profile_operation(self, operation_id: str) -> dict[str, Any] | None:
        operation = await require_runtime().data_center.sqlite.profiles.get_operation(operation_id)
        if operation is None:
            return None
        return {**asdict(operation), "diff": "\n".join(unified_diff(
            operation.before_content.splitlines(), operation.after_content.splitlines(),
            fromfile="before", tofile="after", lineterm="",
        ))}

    async def sync_profile(self, operation_id: str) -> dict[str, Any] | None:
        rt = require_runtime()
        result = await ProfileWriter(rt.data_center.everything_data, rt.memory_store).resume(operation_id)
        return asdict(result) if result else None

    # ==================================================================
    # 实体别名（跨平台身份关联）
    # ==================================================================

    async def list_entity_aliases(self) -> List[Dict[str, Any]]:
        rt = require_runtime()
        return await rt.data_center.sqlite.list_aliases()

    async def link_entity(
        self,
        source_scope_type: str,
        source_scope_id: str,
        target_scope_type: str,
        target_scope_id: str,
    ) -> None:
        rt = require_runtime()
        sqlite = rt.data_center.sqlite
        target_primary = await sqlite.resolve_alias(target_scope_type, target_scope_id)
        p_type, p_id = target_primary if target_primary else (target_scope_type, target_scope_id)
        await sqlite.set_alias(
            scope_type=source_scope_type, scope_id=source_scope_id,
            primary_scope_type=p_type, primary_scope_id=p_id,
        )
        from agent.memory.graph.tools import invalidate_alias_cache
        invalidate_alias_cache()

    async def unlink_entity(self, scope_type: str, scope_id: str) -> bool:
        rt = require_runtime()
        removed = await rt.data_center.sqlite.remove_alias(
            scope_type=scope_type, scope_id=scope_id,
        )
        if removed:
            from agent.memory.graph.tools import invalidate_alias_cache
            invalidate_alias_cache()
        return removed

    # ==================================================================
    # 便签记忆（memory.md + memory/）
    # ==================================================================

    @staticmethod
    def get_notes_path() -> str:
        from agent.memory.notes import get_notes_path
        return str(get_notes_path())

    # ==================================================================
    # 记忆体系铁律文档（config/memory_rules.md，stable 工具块的规则段来源）
    # ==================================================================

    @staticmethod
    def get_memory_rules() -> str:
        from agent.memory.rules_doc import load_rules
        return load_rules()

    @staticmethod
    def save_memory_rules(content: str) -> None:
        from agent.memory.rules_doc import save_rules
        save_rules(content)

    @staticmethod
    def list_memory_files() -> List[Dict[str, str]]:
        from agent.memory.notes import list_all_memory_files
        return list_all_memory_files()

    @staticmethod
    def read_memory_file(file_path: str) -> dict[str, str]:
        from agent.memory.notes import read_note_snapshot
        content, revision = read_note_snapshot(file_path)
        return {"content": content, "revision": revision}

    async def read_note_for_edit(self, file_path: str) -> dict[str, Any]:
        """编辑器保留所见修订的 Markdown 原稿，按行标出工作结论的依据状态。"""
        data: dict[str, Any] = await asyncio.to_thread(self.read_memory_file, file_path)
        _, claims = mask_conclusions(Path(file_path.replace("\\", "/")).as_posix(), data["content"])
        if claims:
            store = require_runtime().memory_store
            evidence = await read_topic_evidence(store.references if store else None, claims)
            data["conclusions"] = [claim.status(evidence) for claim in claims]
        return data

    @staticmethod
    def write_memory_file(file_path: str, content: str, revision: str) -> str:
        from agent.memory.notes import write_note_snapshot
        return write_note_snapshot(file_path, content, expected_revision=revision)

    @staticmethod
    def delete_memory_file(file_path: str, revision: str) -> bool:
        """删除指定 MD 便签文件。主便签 memory.md 不允许删除。"""
        from agent.memory.notes import delete_memory_file, get_notes_path, resolve_memory_file
        if resolve_memory_file(file_path) == get_notes_path().resolve():
            raise ValueError("主便签不允许删除")
        return delete_memory_file(file_path, expected_revision=revision)

    # ==================================================================
    # 文件索引状态
    # ==================================================================

    async def get_index_status(self) -> Dict[str, Any]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        return await store.get_index_status()

    async def resync_files(self, force: bool = False) -> Dict[str, Any]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        from agent.memory.memory_sync import sync_files
        return await sync_files(store, rt.embedder, force=force)

    async def clean_embedding_cache(self) -> Dict[str, Any]:
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        cleaned = await store.clean_embedding_cache()
        return {"cleaned": cleaned}

    # ==================================================================
    # 文档索引（uploads/docs 下的 PDF/Word/文本）
    # ==================================================================

    async def upload_document(self, filename: str, content: bytes | BinaryIO) -> Dict[str, Any]:
        """保存上传文档并立即解析入库，返回索引统计。"""
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        from agent.memory.doc_extract import SUPPORTED_DOC_EXTS

        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_DOC_EXTS:
            return {"error": f"不支持的文档类型: {ext or '无扩展名'}"}
        safe_name = f"{uuid4().int}_{Path(filename).name}"
        dest = store.docs_root / safe_name
        source = BytesIO(content) if isinstance(content, bytes) else content
        try:
            size = await finish_owned(asyncio.create_task(asyncio.to_thread(_write_document, dest, source)))
        except _DocumentSizeError as exc:
            return {"error": str(exc)}
        except asyncio.CancelledError:
            dest.unlink(missing_ok=True)
            raise

        rel_key = f"{_DOC_PREFIX}{safe_name}"
        from agent.memory.memory_sync import index_single_file
        try:
            chunks = await index_single_file(store, rt.embedder, dest, rel_key, force=True)
        except Exception as exc:
            log(f"上传文档索引失败 [{rel_key}]: {exc}", "WARNING", tag="记忆")
            dest.unlink(missing_ok=True)
            return {"error": "文档解析或索引失败，请检查文件格式与索引日志"}
        if chunks <= 0:
            dest.unlink(missing_ok=True)
            return {"error": "文档解析失败或无可用文本"}
        return {
            "ok": True, "path": rel_key, "name": Path(filename).name,
            "reference": ref.key if (ref := file_reference("uploads", safe_name)) else None,
            "size": size, "chunks": chunks,
        }

    async def open_document(self, name: str) -> BinaryIO:
        """只打开仍属于文档索引的上传原件，调用方负责关闭。"""
        from agent.utils.file_snapshot import open_managed_file

        store = require_runtime().memory_store
        if not file_reference("uploads", name) or not store or not await store.get_file(_DOC_PREFIX + name):
            raise FileNotFoundError(name)
        return await asyncio.to_thread(open_managed_file, store.docs_root, name)

    async def list_documents(self) -> List[Dict[str, Any]]:
        """列出已索引的上传文档。"""
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return []
        counts = await store.list_chunk_counts()
        docs: List[Dict[str, Any]] = []
        for f in await store.list_files():
            path = f["path"]
            if not path.startswith(_DOC_PREFIX):
                continue
            name = path[len(_DOC_PREFIX):]
            ts_prefix, _, display = name.partition("_")
            docs.append({
                "path": path,
                "name": display if ts_prefix.isdigit() and display else name,
                "size": f["size"],
                "chunks": counts.get(path, 0),
                "stale": bool(f.get("stale")),
                "indexed_at": f["mtime_ns"] / 1e9,
                "reference": ref.key if (ref := file_reference("uploads", name)) else None,
            })
        return docs

    async def delete_document(self, path: str) -> Dict[str, Any]:
        """删除上传文档：清理索引并移除磁盘文件。"""
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        if not path.startswith(_DOC_PREFIX) or ".." in path:
            return {"error": "非法文档路径"}
        from agent.memory.memory_sync import file_index_lock
        docs_dir = store.docs_root
        disk = (docs_dir / path[len(_DOC_PREFIX):]).resolve()
        if not disk.is_relative_to(docs_dir) or disk == docs_dir:
            return {"error": "非法文档路径"}
        async with file_index_lock(disk):
            try:
                disk.unlink(missing_ok=True)
            except OSError as exc:
                log(f"文档磁盘删除失败 [{disk}]: {exc}", "WARNING")
                return {"error": "文档删除失败"}
            await store.delete_file(path)
        return {"ok": True}

    async def navigate(self, reference: str, offset: int, limit: int, chat_id: str | None) -> dict[str, Any]:
        from agent.memory.note_references import Reference
        from services.chat import ChatService

        ref = Reference.from_input(reference)
        if ref is None:
            raise ValueError("无效的记忆引用")
        navigation = require_runtime().memory_navigation
        if navigation is None:
            raise RuntimeError("记忆导航尚未就绪")
        scope = ChatService.scope_for_chat(chat_id) if chat_id else ""
        return await navigation.read(ref, scope, offset=offset, limit=limit)

    async def get_health_status(self) -> Dict[str, Any]:
        """返回记忆系统综合健康状态。"""
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        health = await store.get_health_status()
        # 分域 embedding 状态：文本域（记忆/对话）与视觉域（贴纸/图片）各自指定模型
        from agent.memory.embedding import get_embedder
        text_embedder = get_embedder("text")
        vision_embedder = get_embedder("vision")
        health["embedding_domains"] = {
            "text": {
                "model": text_embedder.client_name,
                "available": text_embedder.available,
                "dims": text_embedder.dimensions,
            },
            "vision": {
                "model": vision_embedder.client_name,
                "available": vision_embedder.available,
                "dims": vision_embedder.dimensions,
            },
        }
        # 兼容旧字段（跟随文本域）
        health["embedding_available"] = text_embedder.available
        health["embedding_dims"] = text_embedder.dimensions
        # 待后台 worker 回填的向量数（memories / chunks / 对话消息），让异步同步进度可见
        pending = await store.count_pending_embeddings()
        try:
            from core.config import get_config_int
            conv_days = get_config_int("conv_embed_backfill_days", 30)
            pending["conversations"] = await rt.data_center.sqlite.count_pending_conversation_embeddings(conv_days)
            health["embedding_indexes"]["conversations"] = await rt.data_center.sqlite.conversation_embedding_status()
        except Exception as exc:
            log(f"对话向量待回填统计失败: {exc}", "DEBUG")
        else:
            pending["total"] = sum(pending.values())
            health["embedding_pending"] = pending
        health["cognee"] = await self.get_cognee_status()
        return health

    async def reuse_embedding_index(self, index: Literal["memory", "conversations"], revision: str) -> dict[str, Any]:
        """用户确认来源后只补写旧卷标记，不清空向量、调用模型或触发回填。"""
        rt = require_runtime()
        if index == "memory" and rt.memory_store:
            dims = await rt.memory_store.reuse_embeddings(revision)
        elif index == "conversations":
            dims = await rt.data_center.sqlite.reuse_conversation_embeddings(revision)
        else:
            raise ValueError("待复用的文本索引不可用")
        log(f"已确认并复用旧向量 index={index} dims={dims}", tag="记忆")
        return {"ok": True, "dims": dims}

    async def recover_embedding_index(self, index: Literal["memory", "conversations"]) -> dict[str, Any]:
        """显式恢复一个受阻的文本索引，不清理其他卷、贴纸或共享模型缓存。"""
        from agent.memory.embedding import wake_embedding_worker

        rt = require_runtime()
        if not rt.embedder or not rt.embedder.available:
            raise ValueError("文本向量模型未就绪，保留现有索引")
        if index == "memory" and rt.memory_store:
            cleared = await rt.memory_store.rebuild_embeddings(only_if_blocked=True)
        elif index == "conversations":
            cleared = {"conversations": await rt.data_center.sqlite.clear_conversation_embeddings(only_if_blocked=True)}
        else:
            raise ValueError("待恢复的文本索引不可用")
        wake_embedding_worker()
        return {"ok": True, "cleared": cleared}

    async def rebuild_embeddings(self) -> Dict[str, Any]:
        """切换 embedding 模型后的全量向量重建。

        清空记忆/chunk/对话/贴纸的旧向量与 vec 索引，embedder 状态重置，
        后台 EmbeddingWorker 按新模型自动分批回填（含贴纸/图片 backlog）。
        """
        rt = require_runtime()
        store = rt.memory_store
        if not store:
            return {"error": "记忆系统未初始化"}
        cleared = await store.rebuild_embeddings()
        try:
            cleared["conversations"] = await rt.data_center.sqlite.clear_conversation_embeddings()
        except Exception as exc:
            log(f"对话向量清空失败: {exc}", "WARNING")
            cleared["conversations"] = 0
        try:
            from entities.sticker.store import get_sticker_store
            cleared["stickers"] = await get_sticker_store().clear_embeddings()
        except Exception as exc:
            log(f"贴纸向量清空失败: {exc}", "DEBUG")
        if rt.embedder:
            from agent.memory.embedding import invalidate_embedders
            invalidate_embedders()
        from agent.memory.embedding import wake_embedding_worker
        wake_embedding_worker()
        log(f"向量索引重建: 已清空 {cleared}，等待后台按新模型回填", tag="思维")
        return {"ok": True, "cleared": cleared}

    # ==================================================================
    # Cognee 可选后端
    # ==================================================================

    @staticmethod
    async def get_cognee_status() -> Dict[str, Any]:
        from agent.memory.cognee.config import load_cognee_config
        from agent.memory.cognee.runtime import (
            get_cognee_client,
            get_cognee_coordinator,
        )
        from agent.memory.cognee.storage import cognee_storage_stats

        config = load_cognee_config()
        client = get_cognee_client()
        coordinator = get_cognee_coordinator()
        availability = (
            client.availability()
            if client
            else {
                "installed": False,
                "enabled": config.enabled,
                "ready": False,
                "version": "",
                "reason": "运行时未初始化",
                "configuration_required": False,
            }
        )
        availability_data = (
            availability.model_dump()
            if hasattr(availability, "model_dump")
            else availability
        )
        sync = await coordinator.status() if coordinator else None
        return {
            "availability": availability_data,
            "projection": coordinator.rebuild.state.model_dump() if coordinator and coordinator.rebuild.state else None,
            "retirement": coordinator.retirement.status.model_dump() if coordinator else None,
            "resolved": client.resolved_info if client else {},
            "storage": await cognee_storage_stats.get(config.absolute_data_root),
            "sync": sync.model_dump() if sync else {
                "enabled": config.enabled and config.sync_enabled,
                "running": False,
                "pending": 0,
                "failed": 0,
                "synced": 0,
                "last_error": "",
                "last_compact_at": 0.0,
                "last_compact_summary": "",
            },
        }

    @staticmethod
    async def compact_cognee(*, prune_only: bool = False) -> Dict[str, Any]:
        """登记后台索引维护；仅清理版本或同时合并碎片，在批次边界互斥执行。"""
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if not coordinator:
            return {"error": "Cognee 运行时未初始化"}
        return await coordinator.request_compact(prune_only=prune_only)

    async def repair_cognee_coverage(self, namespace: str) -> Dict[str, Any]:
        """同一轮次定向补同步权威覆盖差异，不创建新图。"""
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise RuntimeError("Cognee 未初始化")
        return await coordinator.repair_coverage(namespace)

    async def rebuild_cognee(self, *, restart: bool = False) -> Dict[str, Any]:
        """保留原始内容与旧数据集，后台构建并验收新代际。"""
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise RuntimeError("Cognee 未初始化")
        return await coordinator.request_rebuild(restart=restart)

    @staticmethod
    def _cognee_config_response(config: Any) -> Dict[str, Any]:
        """cognee 配置响应：配置值 + 前端下拉词汇（名单单一权威在后端）。"""
        from agent.llm import get_llm_manager
        from agent.memory.cognee.config import (
            COGNEE_CHAT_PROVIDERS,
            COGNEE_EMBED_PROVIDERS,
            COGNEE_INSTRUCTOR_MODES,
            REASONING_EFFORTS,
        )
        from agent.memory.cognee.llm_bridge import chat_mode_options

        return {
            **config.to_dict(),
            "options": {
                "chat_providers": list(COGNEE_CHAT_PROVIDERS),
                "embed_providers": list(COGNEE_EMBED_PROVIDERS),
                "instructor_modes": list(COGNEE_INSTRUCTOR_MODES),
                "chat_modes": chat_mode_options(get_llm_manager()),
                "reasoning_efforts": list(REASONING_EFFORTS),
                "settings_fields": config.settings_schema(),
            },
        }

    @staticmethod
    def get_cognee_config() -> Dict[str, Any]:
        from agent.memory.cognee.config import load_cognee_config
        return MemoryService._cognee_config_response(load_cognee_config())

    @staticmethod
    async def test_cognee_chat(values: dict[str, Any]) -> dict[str, Any]:
        """仅解析本次提交的聊天草稿，独立验证抽取能力，不读取或更新工作索引。"""
        from agent.memory.cognee.client import CogneeClient
        from agent.memory.cognee.config import CogneeChatModelConfig

        result = await CogneeClient.probe_chat(CogneeChatModelConfig(**values))
        return result.model_dump()

    @staticmethod
    async def save_cognee_config(values: Dict[str, Any]) -> Dict[str, Any]:
        from agent.memory.cognee.config import (
            MODEL_SOURCES,
            CogneeConfig,
            load_cognee_config,
            save_cognee_config,
        )
        from agent.memory.cognee.model_config import validate_chat
        from agent.memory.cognee.runtime import get_cognee_coordinator

        chat = values.get("chat")
        for key, label in (("chat", "抽取"), ("embedding", "向量")):
            model = values.get(key, {})
            if not isinstance(model, dict) or ("source" in model and model["source"] not in MODEL_SOURCES):
                raise ValueError(f"未知的 Cognee {label}模型来源")
        current = load_cognee_config().to_dict()
        for key, value in values.items():
            if isinstance(value, dict) and isinstance(current.get(key), dict):
                current[key].update(value)
            else:
                current[key] = value
        allowed = CogneeConfig.__dataclass_fields__.keys()
        config = CogneeConfig(**{
            key: value for key, value in current.items() if key in allowed
        }).normalized()
        coordinator = get_cognee_coordinator()
        if chat and (not coordinator or not config.enabled):
            validate_chat(config.chat)
        if coordinator:
            coordinator.rebuild.validate_config(config, selected_root=coordinator.config.absolute_data_root)
            # 单独暂停消费不得被失效的模型配置阻止；恢复或其他编辑仍完整校验。
            if values != {"sync_enabled": False}:
                coordinator.client.validate_configuration(config)
        save_cognee_config(config)

        if coordinator:
            await coordinator.reconfigure(config)
        log("Cognee 配置已保存，运行时将在当前批次结束后应用" if coordinator else "Cognee 配置已保存", tag="思维")
        return MemoryService._cognee_config_response(config)

    @staticmethod
    async def retry_cognee_sync() -> int:
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        return await coordinator.retry_failed() if coordinator else 0

    @staticmethod
    async def cognee_sync_issues(after: int) -> dict[str, Any]:
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise RuntimeError("Cognee 运行时未初始化")
        return await coordinator.sync_issues(after)

    @staticmethod
    async def resolve_cognee_sync(queue_id: int, revision: str, action: str) -> dict[str, Any]:
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise RuntimeError("Cognee 运行时未初始化")
        return await coordinator.resolve_issue(queue_id, revision, action)

    @staticmethod
    async def backfill_cognee(
        *,
        limit: int = 0,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if not coordinator:
            return {"error": "Cognee 运行时未初始化"}
        return await coordinator.backfill(limit=limit, dry_run=dry_run)

    @staticmethod
    async def list_cognee_datasets() -> Dict[str, Any]:
        from agent.memory.cognee.generations import generation_catalog
        from agent.memory.cognee.runtime import get_cognee_client, get_cognee_coordinator
        from agent.memory.cognee.storage import cognee_storage_stats
        client = get_cognee_client()
        if not client:
            return {"items": [], "ready": False, "busy": False, "updated_at": 0,
                    "error": "Cognee 运行时未初始化"}
        catalog = client.dataset_catalog()
        coordinator = get_cognee_coordinator()
        storage = await cognee_storage_stats.get(client.config.absolute_data_root)
        return {**catalog, "generations": generation_catalog(
            catalog, coordinator.rebuild.state if coordinator else None, storage),
            "storage_computed_at": storage.get("computed_at", 0)}

    @staticmethod
    async def retire_cognee_generation(namespace: str) -> Dict[str, Any]:
        from agent.memory.cognee.runtime import get_cognee_coordinator

        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise ValueError("Cognee 运行时未初始化")
        result = await coordinator.retirement.request_generation(namespace)
        return result.model_dump()

    @staticmethod
    async def retire_cognee_dataset(dataset_id: str) -> Dict[str, Any]:
        from agent.memory.cognee.runtime import get_cognee_coordinator

        coordinator = get_cognee_coordinator()
        if coordinator is None:
            raise ValueError("Cognee 运行时未初始化")
        result = await coordinator.retirement.request(dataset_id)
        return result.model_dump()

    @staticmethod
    async def improve_cognee(dataset_name: str, *, review_conflicts: bool = False,
                             build_global_context_index: bool = True) -> Any:
        from agent.memory.cognee.runtime import get_cognee_coordinator
        coordinator = get_cognee_coordinator()
        if not coordinator:
            return {"error": "Cognee 运行时未初始化"}
        result = await coordinator.improve(dataset_name, review_conflicts=review_conflicts,
                                           build_global_context_index=build_global_context_index)
        if hasattr(result, "model_dump"):
            return result.model_dump(mode="json")
        return result

    async def list_goals(self, status: str = "all", include_archived: bool = False) -> List[Dict[str, Any]]:
        """按统一规划契约列出目标。"""
        store = require_runtime().memory_store
        if store is None:
            return []
        return [goal_ops.goal_view(entry, goal) async for entry, goal in goal_ops.iter_goals(
            store, status=status, include_archived=include_archived,
        )]

    async def get_goal(self, goal_id: str) -> Optional[Dict[str, Any]]:
        store = require_runtime().memory_store
        if store is None:
            return None
        entry, goal = await goal_ops.find_goal(store, goal_id, include_archived=True)
        if entry is not None and goal is not None:
            return goal_ops.goal_view(entry, goal)
        return await goal_ops.terminal_receipt(store, goal_id)

    async def create_goal(
        self, title: str, description: str = "", steps: Optional[List[str]] = None,
        due_time: Optional[str] = None, recurring: bool = False,
    ) -> Dict[str, Any]:
        store = require_runtime().memory_store
        if store is None:
            raise RuntimeError("记忆系统未初始化")
        return await goal_ops.create_goal(store, title, description, steps,
                                          recurring=recurring, due_time=due_time, actor="web")

    async def update_goal(
        self, goal_id: str, title: Optional[str] = None, description: Optional[str] = None,
        status: Optional[str] = None, steps: Optional[List[Dict[str, Any]]] = None,
        due_time: Optional[str] = None, recurring: Optional[bool] = None, *, expected_version: int = 0,
    ) -> Optional[Dict[str, Any]]:
        store = require_runtime().memory_store
        if store is None:
            return None
        entry, goal = await goal_ops.find_goal(store, goal_id)
        if entry is None or goal is None:
            return None
        return await goal_ops.update_goal(store, entry, goal, expected_version=expected_version,
                                          title=title, description=description, status=status, steps=steps,
                                          due_time=due_time, recurring=recurring, actor="web")

    async def restore_goal(self, goal_id: str, *, expected_version: int) -> bool:
        """按所见版本取回归档，保留原目标状态、步骤和备注。"""
        from agent.planning import situation

        store = require_runtime().memory_store
        if store is None:
            return False
        entry, _ = await goal_ops.find_goal(store, goal_id, include_archived=True)
        if entry is None or entry.id is None:
            return False
        if entry.version != expected_version:
            raise GoalConflict("目标版本已变化，请刷新后重试")
        if entry.archived_at:
            if not await store.restore_memory(entry.id, actor="web", expected_version=expected_version):
                raise GoalConflict("归档已变化，请刷新后重试")
            situation.invalidate()
        return True

    async def delete_goal(self, goal_id: str, *, expected_version: int | None = None) -> bool:
        from agent.planning.tracker import remove_goal

        store = require_runtime().memory_store
        if store is None:
            return False
        entry, goal = await goal_ops.find_goal(store, goal_id)
        if entry is None:
            return False
        return await remove_goal(entry, store=store, goal=goal, actor="web", expected_version=expected_version)
