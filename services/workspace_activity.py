"""工作区实时过程投影：按轮次归并思考、工具与文件变更，限量保留近期记录。

模型不可见；展示实际完成调用的模型与用量，不增加 token 或改变缓存前缀。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from copy import deepcopy
from typing import Any

from core.activity import (
    ACTIVITY_TEXT_LIMIT,
    EVENT_ACTIVITY_CONTEXT,
    EVENT_ACTIVITY_FINISHED,
    EVENT_ACTIVITY_STARTED,
    EVENT_ACTIVITY_STEP,
    EVENT_ACTIVITY_UPDATE,
    EVENT_BACKGROUND_TASK_UPDATED,
    current_activity_id,
    tool_step_id,
)
from core.event_bus import (
    EVENT_DELEGATION_RESOLVED,
    EVENT_DELEGATION_STARTED,
    EVENT_PLAN_CANCELLED,
    EVENT_PLAN_DELETED,
    EVENT_PLAN_STATUS_CHANGED,
    EVENT_PLAN_STEP_UPDATED,
    EVENT_PLAN_SUBMITTED,
    EVENT_THINKING_LLM_DISPATCH,
    EVENT_THINKING_LLM_END,
    EVENT_THINKING_LLM_START,
    EVENT_THINKING_PHASE_CHANGE,
    EVENT_THINKING_TOOL_END,
    EVENT_THINKING_TOOL_START,
    event_bus,
)
from core.hooks import EVENT_HOOK_EXECUTION
from core.realtime_hub import publish
from core.sanitizer import sanitize_text
from core.stream_events import EVENT_ASSISTANT_DELTA, EVENT_FILE_DIFF
from services.activity_presentation import (
    presentation_label,
    relative_workspace_path,
    source_reference,
    tool_presentation_owner,
    tool_targets,
)
from services.activity_skills import mcp_status_facts, merge_skill_evidence, record_skill_read

MAX_RUNS = 20
MAX_ENTRIES = 120
MAX_RUN_TEXT = 256_000
MAX_TEXT = ACTIVITY_TEXT_LIMIT


def _text_size(value: Any) -> int:
    """计算过程记录持有的文本量，不创建序列化副本。"""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_text_size(item) for item in value.values())
    if isinstance(value, list):
        return sum(_text_size(item) for item in value)
    return 0


class WorkspaceActivityService:
    """独立于频道和详细追踪的有界实时过程，快照支持刷新和断线恢复。"""

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._revision = 0
        self._epoch = uuid.uuid4().hex
        self._started = False
        self._pending: dict[str, asyncio.TimerHandle] = {}

    def start(self) -> None:
        """幂等订阅运行时过程事件。"""
        if self._started:
            return
        self._started = True
        for event, handler in (
            (EVENT_THINKING_PHASE_CHANGE, self._phase_change),
            (EVENT_ACTIVITY_STARTED, self._start),
            (EVENT_ACTIVITY_FINISHED, self._finish),
            (EVENT_ACTIVITY_CONTEXT, self._context),
            (EVENT_ACTIVITY_UPDATE, self._context_update),
            (EVENT_ACTIVITY_STEP, self._step),
            (EVENT_HOOK_EXECUTION, self._hook),
            (EVENT_ASSISTANT_DELTA, self._delta),
            (EVENT_THINKING_LLM_START, self._llm_start),
            (EVENT_THINKING_LLM_DISPATCH, self._llm_dispatch),
            (EVENT_THINKING_LLM_END, self._llm_end),
            (EVENT_THINKING_TOOL_START, self._tool_start),
            (EVENT_THINKING_TOOL_END, self._tool_end),
            (EVENT_FILE_DIFF, self._file),
            (EVENT_DELEGATION_STARTED, self._delegation_start),
            (EVENT_DELEGATION_RESOLVED, self._delegation_end),
            (EVENT_BACKGROUND_TASK_UPDATED, self._background),
            (EVENT_PLAN_SUBMITTED, self._plan_start),
            (EVENT_PLAN_STEP_UPDATED, self._plan_step),
            (EVENT_PLAN_STATUS_CHANGED, self._plan_status),
            (EVENT_PLAN_CANCELLED, self._plan_cancel),
            (EVENT_PLAN_DELETED, self._plan_delete),
        ):
            event_bus.on(event, handler, owner="workspace-activity")

    def stop(self) -> None:
        """解除订阅并取消待发送帧。"""
        event_bus.off_by_owner("workspace-activity")
        self._started = False
        for timer in self._pending.values():
            timer.cancel()
        self._pending.clear()
        for run in self._runs.values():
            if run["status"] == "running":
                run["status"] = "interrupted"
                run["can_stop"] = False
                run["ended_at"] = time.time()
                for entry in run["entries"]:
                    if entry.get("status") in {"running", "queued"}:
                        entry["status"] = "interrupted"
                        entry["duration_ms"] = max(0, round((run["ended_at"] - entry["ts"]) * 1000))
                self._changed(run, immediate=True)

    def snapshot(self, *, epoch: str = "", since_revision: int | None = None) -> dict[str, Any]:
        """返回脱敏快照；同进程增量只复制变化轮次，并附存续 ID 以同步淘汰。"""
        incremental = epoch == self._epoch and since_revision is not None and 0 <= since_revision <= self._revision
        runs = [run for run in self._runs.values() if not incremental or run["revision"] > since_revision]
        snapshot: dict[str, Any] = {"epoch": self._epoch, "revision": self._revision, "runs": deepcopy(runs)}
        if incremental:
            snapshot["retained_ids"] = list(self._runs)
        return snapshot

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """读取单轮快照；控制操作不持有展示状态的可变引用。"""
        run = self._runs.get(run_id)
        return deepcopy(run) if run is not None else None

    def latest_conversation(self, scope: str) -> str | None:
        """返回会话最近轮次，避免旧页面操作作用于后续执行。"""
        return next((run["id"] for run in reversed(self._runs.values())
                     if run["scope"] == scope and run["kind"] == "conversation"), None)

    def set_control(self, run_id: str, state: str) -> None:
        """发布本轮控制请求状态；执行终态仍由思维循环确认。"""
        run = self._runs.get(run_id)
        if run is not None:
            run["control"] = state
            self._changed(run, immediate=True)

    def clear_history(self) -> dict[str, Any]:
        """清除已结束的执行树，仅保留仍有执行或排队工作的完整父子调用树。"""
        if not self._runs:
            return self.snapshot()
        runs = list(self._runs.values())
        kept = {run["id"] for run in runs if run["status"] == "running"
                or any(e.get("status") in {"running", "queued"} for e in run["entries"])}

        while True:
            current = [run for run in runs if run["id"] in kept]
            parents = {run["parent_id"] for run in current}
            connected = {run["id"] for run in runs if run["parent_id"] in kept or run["id"] in parents}
            if connected <= kept:
                break
            kept |= connected
        removed = set(self._runs) - kept
        if not removed:
            return self.snapshot()
        for run_id in removed:
            self._runs.pop(run_id)
            timer = self._pending.pop(run_id, None)
            if timer:
                timer.cancel()
        self._revision += 1
        snapshot = self.snapshot()
        publish({"event": "activity_snapshot", **snapshot})
        return snapshot

    def _get(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        return self._runs.get(str(payload.get("turn_id") or current_activity_id.get()))

    def _changed(self, run: dict[str, Any], *, immediate: bool = False) -> None:
        entries = run["entries"]
        size = _text_size(entries)
        while len(entries) > MAX_ENTRIES or (size > MAX_RUN_TEXT and len(entries) > 1):
            index = next((i for i, entry in enumerate(entries) if entry.get("status") not in {"running", "queued"}), 0)
            size -= _text_size(entries.pop(index))
            run["truncated"] = True
        self._revision += 1
        run["revision"] = self._revision
        run["updated_at"] = time.time()
        run_id = run["id"]
        if immediate:
            timer = self._pending.pop(run_id, None)
            if timer:
                timer.cancel()
            self._flush(run_id)
        elif run_id not in self._pending:
            self._pending[run_id] = asyncio.get_running_loop().call_later(0.1, self._flush, run_id)

    def _flush(self, run_id: str) -> None:
        self._pending.pop(run_id, None)
        run = self._runs.get(run_id)
        if run is not None:
            publish({"event": "activity" if run["status"] == "running" else "activity_end",
                     "epoch": self._epoch, "run": deepcopy(run)},
                    supersedes=lambda frame: frame.get("event") in {"activity", "activity_end"}
                    and frame.get("epoch") == self._epoch
                    and frame.get("run", {}).get("id") == run_id
                    and frame["run"]["revision"] <= run["revision"])

    def _append(self, run: dict[str, Any], entry: dict[str, Any]) -> None:
        run["entry_count"] += 1
        entry.setdefault("id", f'{run["id"]}:{run["entry_count"]}')
        entry.setdefault("ts", time.time())
        entry.setdefault("generation", run["generation"])
        run["entries"].append(entry)

    async def _phase_change(self, payload: dict[str, Any]) -> None:
        """所有回复与后台思维工作释放后，通知状态面核对可能过期的忙碌快照。"""
        if payload.get("phase") == "idle" and payload.get("prev_phase") not in {"idle", "accepting"}:
            publish({"event": "runtime_idle"})

    async def _start(self, payload: dict[str, Any]) -> None:
        run_id = str(payload["turn_id"])
        if run_id in self._runs:
            return
        initiator = payload.get("initiator")
        run: dict[str, Any] = {
            "id": run_id, "scope": str(payload.get("scope", "")),
            "origin_scope": str(payload.get("origin_scope", "")),
            "parent_id": str(payload.get("parent_id", "")), "actor": str(payload.get("actor", "")),
            "label": presentation_label(str(payload.get("label", ""))),
            "kind": str(payload.get("kind", "reflection")), "owner_id": str(payload.get("owner_id", "")),
            "trigger": sanitize_text(str(payload.get("trigger", "")))[:100],
            "initiator": {key: sanitize_text(str(initiator.get(key, "")))[:100] for key in ("id", "name")}
            if isinstance(initiator, dict) else None,
            "source": source_reference(str(payload.get("origin_scope") or payload.get("scope") or "")),
            "input": sanitize_text(str(payload.get("label", "")))[:MAX_TEXT],
            "generation": 0,
            "status": "running", "started_at": payload.get("started_at") or time.time(), "ended_at": None,
            "can_stop": bool(payload.get("can_stop")),
            "entries": [], "skills": [], "entry_count": 0, "truncated": False,
        }
        if run["kind"] == "conversation" and run["source"]["channel"] == "webui" and payload.get("message_id"):
            run["message_id"] = str(payload["message_id"])[:64]
        self._runs[run_id] = run
        if run["owner_id"]:
            found = self._find_entry("delegation", run["owner_id"])
            if found:
                parent, entry = found
                entry.update(status="running", run_id=run_id)
                self._changed(parent)
        while len(self._runs) > MAX_RUNS:
            key = next((key for key, item in self._runs.items() if item["status"] != "running"
                        and not any(entry.get("status") == "running" for entry in item["entries"])), next(iter(self._runs)))
            self._runs.pop(key)
            timer = self._pending.pop(key, None)
            if timer:
                timer.cancel()
        self._changed(run, immediate=True)

    async def _finish(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        run["status"] = str(payload["status"])
        run["error"] = sanitize_text(str(payload.get("error", "")))[:MAX_TEXT]
        run["limit"] = deepcopy(payload.get("limit"))
        if payload.get("through_message_id"):
            run["through_message_id"] = payload["through_message_id"]
        run["ended_at"] = time.time()
        run["can_stop"] = False
        for entry in run["entries"]:
            if entry["kind"] in {"tool", "model", "context", "phase"} and entry.get("status") == "running":
                entry["status"] = "interrupted"
                entry["duration_ms"] = max(0, round((run["ended_at"] - entry["ts"]) * 1000))
        self._changed(run, immediate=True)

        if run["kind"] == "delegation" and run["status"] in {"failed", "cancelled", "interrupted"}:
            await self._delegation_end({"delegation_id": run["owner_id"], "success": False,
                                        "cancelled": run["status"] != "failed", "error": run["error"]})

    async def _step(self, payload: dict[str, Any]) -> None:
        """阶段按稳定 ID 更新，迟到的终态仍归属发起执行。"""
        run = self._get(payload)
        if run is None:
            return
        entry = next((item for item in run["entries"] if item["id"] == payload["id"]), None)
        if entry is None:
            entry = {"id": str(payload["id"]), "kind": "phase", "name": str(payload["name"]), "ts": payload["ts"]}
            self._append(run, entry)
        entry.update(status=payload["status"], duration_ms=payload.get("duration_ms", 0),
                     detail=sanitize_text(str(payload.get("detail", "")))[:1200],
                     error=sanitize_text(str(payload.get("error", "")))[:1200])
        self._changed(run, immediate=True)

    async def _hook(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        entry = next((item for item in run["entries"]
                      if item["kind"] == "hook" and item["id"] == payload["id"]), None)
        if entry is None:
            entry = {"kind": "hook", "id": str(payload["id"]), "ts": payload["started_at"]}
            self._append(run, entry)
        entry.update({key: sanitize_text(str(payload.get(key, "")))[:1200]
                      for key in ("name", "event", "mode", "status", "detail", "source", "scope")})
        entry["duration_ms"] = payload.get("duration_ms", 0)
        for key in ("task_id", "activity_ids", "phase", "operation", "updated_at", "model_calls", "tool_calls", "context_mode", "context_messages", "judgments"):
            if key in payload:
                entry[key] = deepcopy(payload[key])
        self._changed(run)

    async def _context(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None or run["status"] != "running":
            return
        entry = next((item for item in reversed(run["entries"])
                      if item["kind"] == "context" and item["status"] == "running"), None)
        if entry is None:
            entry = {"kind": "context", "status": "running", "blocks": [], "block_count": 0}
            self._append(run, entry)
        remaining = MAX_TEXT
        blocks = []
        for block in payload.get("blocks", [])[:16]:
            content = sanitize_text(str(block.get("content", "")))
            if remaining <= 0:
                break
            blocks.append({"layer": str(block.get("layer", "")),
                           "label": sanitize_text(str(block.get("label", "")))[:100],
                           "content": content[:remaining]})
            remaining -= len(content)
        entry.update(status=payload["status"], blocks=blocks,
                     skills=[{**fact, "name": sanitize_text(str(fact["name"]))[:200],
                              "description": sanitize_text(str(fact.get("description", "")))[:300],
                              **({"mcp_status": mcp_status_facts(fact["mcp_status"])} if "mcp_status" in fact else {})}
                             for fact in payload.get("skills", [])[:16]],
                     block_count=payload.get("block_count", 0),
                     duration_ms=payload.get("duration_ms", 0),
                     error=sanitize_text(str(payload.get("error", "")))[:MAX_TEXT],
                     truncated=bool(payload.get("truncated")) or remaining < 0)
        if "recall" in payload:
            entry["recall"] = deepcopy(payload["recall"])
        if entry["status"] == "done":
            merge_skill_evidence(run, entry["skills"])
        self._changed(run)

    async def _context_update(self, payload: dict[str, Any]) -> None:
        """按当前执行归属记录增量上下文，保留来源与截断事实。"""
        run = self._get(payload)
        if run is None or run["status"] != "running":
            return
        remaining = MAX_TEXT
        items = []
        for item in payload.get("items", [])[:20]:
            if remaining <= 0:
                break
            content = sanitize_text(str(item.get("content", "")))
            items.append({"source": source_reference(str(item.get("scope", ""))),
                          "role": str(item.get("role", "system")),
                          "message_id": sanitize_text(str(item.get("message_id", "")))[:100],
                          "ts": item.get("ts", 0), "content": content[:remaining]})
            remaining -= len(content)
        if not items:
            return
        self._append(run, {"kind": "notice", "origin": payload["origin"],
                           "iteration": payload["iteration"], "items": items,
                           "count": payload["count"], "deferred": payload.get("deferred", 0),
                           "truncated": bool(payload.get("truncated")) or remaining < 0})
        self._changed(run)

    async def _delta(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None or run["status"] != "running":
            return
        entries = run["entries"]
        if payload.get("reset"):
            run["entries"] = [entry for entry in entries if entry["kind"] not in {"thinking", "text"}
                              or entry.get("generation") != run["generation"]]
        else:
            if not payload.get("delta"):
                return
            kind = "thinking" if payload.get("reasoning") else "text"
            if not entries or entries[-1]["kind"] != kind:
                self._append(run, {"kind": kind, "content": ""})
            entry = run["entries"][-1]
            text = entry["content"] + str(payload.get("delta", ""))
            entry["content"] = sanitize_text(text[-MAX_TEXT:])
            entry["truncated"] = entry.get("truncated", False) or len(text) > MAX_TEXT
        self._changed(run)

    async def _llm_start(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        run["generation"] += 1
        self._append(run, {"kind": "model", "name": str(payload.get("model", "")), "status": "running",
                           "call_id": str(payload.get("call_id", "")), "purpose": str(payload.get("purpose", ""))})
        self._changed(run)

    @staticmethod
    def _model_entry(run: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
        call_id = str(payload.get("call_id", ""))
        return next((entry for entry in reversed(run["entries"]) if entry["kind"] == "model"
                     and (entry.get("call_id") == call_id if call_id else entry.get("generation") == run["generation"])), None)

    async def _llm_dispatch(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None or run["status"] != "running":
            return
        model = self._model_entry(run, payload)
        if model and model["status"] == "running":
            model["reasoning_effort"] = payload["reasoning_effort"]
            if payload.get("model"):
                model["name"] = str(payload["model"])
            self._changed(run)

    async def _llm_end(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        model = self._model_entry(run, payload)
        generation = model["generation"] if model else run["generation"]
        entries = [entry for entry in run["entries"] if entry.get("generation") == generation]
        if model:
            if payload.get("model"):
                model["name"] = str(payload["model"])
            if payload.get("reasoning_effort") is not None:
                model["reasoning_effort"] = payload["reasoning_effort"]
            model.update(status="interrupted" if payload.get("cancelled") else "error" if payload.get("error") else "done",
                         error=sanitize_text(str(payload.get("error", "")))[:MAX_TEXT],
                         duration_ms=payload.get("duration_ms", 0), ttft_ms=payload.get("ttft_ms"))
            usage = payload.get("usage") or {}
            model["usage"] = {key: usage[key] for key in (
                "total_input_tokens", "completion_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens", "cache_observable",
            ) if key in usage}
        for kind, field in (() if payload.get("purpose") == "compress" else (("thinking", "reasoning_content"), ("text", "content"))):
            content = str(payload.get(field) or "")
            if content and not any(entry["kind"] == kind for entry in entries):
                self._append(run, {"kind": kind, "generation": generation, "content": sanitize_text(content)[:MAX_TEXT],
                                   "truncated": len(content) > MAX_TEXT or bool(payload.get("reasoning_truncated" if kind == "thinking" else "content_truncated"))})
        self._changed(run)

    def _tool_entry(self, run: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
        """按执行轮次定位调用；派发前被拒绝的工具可能只有终态事件。"""
        if not payload.get("tool_id") or payload.get("tool_name") == "end_reply":
            return None
        key = tool_step_id(payload, run["generation"])
        entry = next((item for item in reversed(run["entries"]) if item["kind"] == "tool" and item["id"] == key), None)
        if entry is not None or not payload.get("tool_name"):
            return entry
        name = str(payload["tool_name"])
        arguments = str(payload.get("arguments") or payload.get("arguments_preview", ""))
        entry = {
            "id": key, "kind": "tool", "name": name, "owner": tool_presentation_owner(name),
            "arguments": sanitize_text(arguments)[:MAX_TEXT], "targets": tool_targets(arguments, name),
            "request_id": str((payload.get("request") or {}).get("request_id", "")),
            "truncated": bool(payload.get("arguments_truncated")) or len(arguments) > MAX_TEXT, "status": "running",
        }
        self._append(run, entry)
        return entry

    async def _tool_start(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is not None and self._tool_entry(run, payload) is not None:
            self._changed(run)

    async def _tool_end(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None or (entry := self._tool_entry(run, payload)) is None:
            return
        result = sanitize_text(str(payload.get("result") or payload.get("result_preview") or payload.get("error") or ""))
        status = "interrupted" if payload.get("cancelled") else "done" if payload.get("success") else "error"
        entry.update(status=status, result=result[:MAX_TEXT],
                     truncated=entry.get("truncated", False) or bool(payload.get("result_truncated")) or len(result) > MAX_TEXT,
                     duration_ms=payload.get("duration_ms", 0))
        record_skill_read(run, entry)
        self._changed(run)

    async def _file(self, payload: dict[str, Any]) -> None:
        raw_diff = sanitize_text(str(payload.get("diff", "")))
        entry = {"kind": "file", "path": relative_workspace_path(str(payload.get("path", ""))),
                 "diff": raw_diff[:MAX_TEXT],
                 "operation": payload.get("operation", "renamed" if payload.get("move_from") else "modified"),
                 "truncated": bool(payload.get("truncated")) or len(raw_diff) > MAX_TEXT,
                 "move_from": relative_workspace_path(str(payload.get("move_from") or "")),
                 "binary": bool(payload.get("binary")),
                 "additions": payload.get("additions", 0), "removals": payload.get("removals", 0)}
        publish({"event": "file_diff", **entry})
        run = self._get(payload)
        if run is None:
            return
        self._append(run, entry)
        self._changed(run)

    def _find_entry(self, kind: str, entry_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        for run in reversed(list(self._runs.values())):
            for entry in run["entries"]:
                if entry["kind"] == kind and entry["id"] == entry_id:
                    return run, entry
        return None

    async def _background(self, payload: dict[str, Any]) -> None:
        """按发起轮次更新后台状态，完成后仍可查看结果；已专门展示的执行不重复投影。"""
        if payload["kind"] in {"delegation", "llm_hook"}:
            return
        run = self._get(payload)
        if run is None:
            return
        task_id = str(payload["task_id"])
        entry = next((item for item in run["entries"] if item["kind"] == "background" and item["id"] == task_id), None)
        if entry is None:
            entry = {"kind": "background", "id": task_id, "ts": payload["started_at"],
                     "task_kind": str(payload["kind"]), "status": "running",
                     "description": sanitize_text(str(payload["description"]))[:300]}
            self._append(run, entry)
        if entry["status"] != "running":
            return
        entry.update(status=payload["status"], result=sanitize_text(str(payload["result"]))[:MAX_TEXT])
        if payload["finished_at"]:
            entry["duration_ms"] = max(0, round((payload["finished_at"] - payload["started_at"]) * 1000))
        self._changed(run, immediate=entry["status"] != "running")

    async def _delegation_start(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        self._append(run, {"kind": "delegation", "id": str(payload["delegation_id"]),
                           "goal": sanitize_text(str(payload.get("goal", "")))[:2000],
                           "agent": str(payload.get("agent") or payload.get("role") or ""),
                           "status": "queued", "background": bool(payload.get("background"))})
        self._changed(run)

    async def _delegation_end(self, payload: dict[str, Any]) -> None:
        found = self._find_entry("delegation", str(payload.get("delegation_id", "")))
        if found:
            run, entry = found
            entry.update(status="cancelled" if payload.get("cancelled") else "done" if payload.get("success") else "error",
                         result=sanitize_text(str(payload.get("output") or payload.get("error") or ""))[:MAX_TEXT],
                         duration_ms=round((time.time() - entry["ts"]) * 1000))
            self._changed(run, immediate=True)
        if not payload.get("success"):
            for child in self._runs.values():
                if child["kind"] == "delegation" and child["owner_id"] == payload.get("delegation_id"):
                    child["status"] = "cancelled" if payload.get("cancelled") else "failed"
                    child["error"] = sanitize_text(str(payload.get("error") or ""))[:MAX_TEXT]
                    child["ended_at"] = child["ended_at"] or time.time()
                    self._changed(child, immediate=True)

    async def _plan_start(self, payload: dict[str, Any]) -> None:
        run = self._get(payload)
        if run is None:
            return
        self._append(run, {"kind": "plan", "id": str(payload["plan_id"]),
                           "goal": sanitize_text(str(payload.get("goal", "")))[:2000],
                           "files": sanitize_text(str(payload.get("files", "")))[:2000],
                           "risks": sanitize_text(str(payload.get("risks", "")))[:2000],
                           "steps": [{"content": sanitize_text(str(s.get("content", "")))[:2000],
                                      "status": str(s.get("status", "pending")), "note": ""}
                                     for s in payload.get("steps", [])[:80]], "status": "running"})
        self._changed(run)

    async def _plan_step(self, payload: dict[str, Any]) -> None:
        found = self._find_entry("plan", str(payload.get("plan_id", "")))
        if found:
            run, entry = found
            index = payload.get("step_index", -1)
            if isinstance(index, int) and 0 <= index < len(entry["steps"]):
                entry["steps"][index].update(status=payload.get("step_status", "pending"),
                                             note=sanitize_text(str(payload.get("note", "")))[:2000])
                self._changed(run)

    async def _plan_status(self, payload: dict[str, Any]) -> None:
        found = self._find_entry("plan", str(payload.get("plan_id", "")))
        if found:
            run, entry = found
            entry["status"] = str(payload.get("goal_status", "cancelled"))
            self._changed(run, immediate=True)

    async def _plan_cancel(self, payload: dict[str, Any]) -> None:
        await self._plan_status({**payload, "goal_status": "cancelled"})

    async def _plan_delete(self, payload: dict[str, Any]) -> None:
        await self._plan_status({**payload, "goal_status": "deleted"})


workspace_activity = WorkspaceActivityService()
