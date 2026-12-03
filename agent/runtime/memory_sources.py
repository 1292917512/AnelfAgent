"""为记忆导航装配规划、技能、画像和会话各自的只读入口。"""

from __future__ import annotations

import asyncio
from typing import Any

from agent.artifacts import history_for_scope
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_utils import hash_text
from agent.memory.navigation import accessible
from agent.memory.note_references import Reference
from agent.memory.profiles import ProfileWriter
from agent.messages import build_scope_id, parse_entity_scope
from agent.planning.goals import find_goal, goal_index
from agent.skills.skill_store import SkillStore
from agent.storage.data_center import DataCenter
from agent.storage.work_history import WorkCoverage
from agent.task.history import get_history


class DomainSources:
    def __init__(self, store: MemoryStore, skills: SkillStore, data: DataCenter) -> None:
        self.store = store
        self.skills = skills
        self.sqlite = data.sqlite
        self.profiles = ProfileWriter(data.everything_data, store)

    async def read(self, ref: Reference, scope: str) -> dict[str, Any] | None:
        key = ref.parts[0]
        if ref.kind in ("goal", "goal_step"):
            entry, goal = await find_goal(self.store, key, include_archived=True)
            if entry is None or goal is None or not accessible(entry, scope):
                return None
            if ref.kind == "goal":
                return goal_index(entry, goal)
            step = next((s for s in goal["steps"] if s["step_id"] == ref.parts[1]), None)
            return {"goal": key, "version": entry.version, **step} if step else None
        if ref.kind == "skill":
            if self.skills.normalize_name(key) != key:
                return None
            skill = await asyncio.to_thread(self.skills.get, key)
            if skill:
                return {"name": skill.name, "state": skill.state.value, "description": skill.description[:400],
                        "revision": hash_text(skill.content)}
        elif ref.kind == "task":
            records = await asyncio.to_thread(get_history, key, with_ids=True)
            row = next((r for r in records if r.get("record_id") == ref.parts[1]), None)
            if row:
                return history_for_scope(row, scope)
        elif ref.kind == "profile":
            kind, adapter, base, _ = parse_entity_scope(key)
            if key == "agent:self":
                kind, base = "agent", "self"
            if kind and base:
                data = await self.profiles.read(kind, build_scope_id(adapter, base))
                if data["personality"]:
                    return {"scope_type": data["scope_type"], "scope_id": data["scope_id"],
                            "revision": data["revision"], "excerpt": data["personality"][:400]}
        elif ref.kind == "message" or (ref.kind == "work" and key == scope):
            row_id = int(ref.parts[1])
            if ref.kind == "work":
                rows = await self.sqlite.recent_work(key, row_id=row_id)
                if rows and str(rows[0].ts_ns) == ref.parts[2] and rows[0].coverage != WorkCoverage.SUMMARY:
                    return {"coverage": rows[0].coverage.label, "excerpt": rows[0].summary[:800], "row_id": str(row_id)}
            else:
                kind, adapter, base, session = parse_entity_scope(key)
                sid = build_scope_id(adapter, base, "#" + session if session else "")
                messages = await self.sqlite.fetch_conversation_from_id(kind, sid, row_id, limit=1)
                if messages and messages[0]["id"] == row_id:
                    row = messages[0]
                    if hash_text(row["role"] + "\n" + row["content"]) == ref.parts[2]:
                        return {"source": "conversation", "scope": key, "role": row["role"],
                                "row_id": str(row_id), "excerpt": row["content"][:500]}
        return None
