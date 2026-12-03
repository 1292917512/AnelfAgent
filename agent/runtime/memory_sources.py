"""为记忆导航装配规划、技能、画像和会话各自的只读入口。"""

from __future__ import annotations

import asyncio
from typing import Any

from agent.artifacts import history_for_scope
from agent.memory.graph.verification import message_source_key
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_utils import hash_text
from agent.memory.navigation import accessible
from agent.memory.note_references import Reference, note_citations, positive_id
from agent.memory.profiles import ProfileWriter
from agent.messages import build_entity_scope, build_scope_id, parse_entity_scope
from agent.planning.goals import find_goal, goal_index
from agent.planning.references import citing_steps, step_sources
from agent.runtime.skill_references import SkillReferences, skill_sources
from agent.skills.skill_store import SkillStore
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.work_history import WorkCoverage
from agent.task.history import get_history


class DomainSources:
    def __init__(self, store: MemoryStore, skills: SkillStore, sqlite: SqliteBackend, profiles: ProfileWriter) -> None:
        self.store = store
        self.skills = skills
        self.skill_references = SkillReferences(skills)
        self.sqlite = sqlite
        self.profiles = profiles

    async def _message(self, scope: str, row_id: int) -> dict[str, Any] | None:
        kind, adapter, base, session = parse_entity_scope(scope)
        if not kind:
            return None
        sid = build_scope_id(adapter, base, "#" + session if session else "")
        messages = await self.sqlite.fetch_conversation_from_id(kind, sid, row_id, limit=1)
        return messages[0] if messages and messages[0]["id"] == row_id else None

    async def relation_messages(self, claims: list[dict[str, Any]]) -> list[str]:
        refs = []
        for claim in claims[:8]:
            if not isinstance(claim, dict) or claim.get("role") != "user":
                continue
            entity, identifier = claim.get("entity"), claim.get("message_id")
            if not isinstance(entity, str) or not isinstance(identifier, (int, str)) or not positive_id(str(identifier)):
                continue
            kind, _, value = entity.partition(":")
            scope = build_entity_scope(kind, "", value) if kind in ("user", "group") else entity
            row = await self._message(scope, int(identifier))
            if row and row["role"] == "user" and message_source_key(entity, identifier, row["content"]) == claim.get("key"):
                digest = hash_text("user\n" + row["content"])
                refs.append(Reference("message", (scope, str(row["id"]), digest)).key)
        return list(dict.fromkeys(refs))

    async def backlinks(self, targets: list[str], scope: str, offset: int, limit: int) -> list[str]:
        skills = await asyncio.to_thread(self.skill_references.citing, targets)
        page = skills[offset:offset + limit]
        if len(page) < limit:
            tail = await citing_steps(self.store, targets, scope, max(0, offset - len(skills)), limit - len(page))
            page.extend(tail)
        return page

    async def read(self, ref: Reference, scope: str) -> dict[str, Any] | None:
        key = ref.parts[0]
        if ref.kind in ("goal", "goal_step"):
            entry, goal = await find_goal(self.store, key, include_archived=True)
            if entry is None or goal is None or not accessible(entry, scope):
                return None
            if ref.kind == "goal":
                return {**goal_index(entry, goal), "tags": entry.tags,
                        "source_references": [*(Reference("goal_step", (key, step["step_id"])).key for step in goal["steps"]),
                                              *(link.target for link in note_citations(goal.get("description") or ""))]}
            step = next((s for s in goal["steps"] if s["step_id"] == ref.parts[1]), None)
            if step:
                return {"goal": key, "version": entry.version, **step, "source_references": step_sources(step)}
            return None
        if ref.kind == "skill":
            if self.skills.normalize_name(key) != key:
                return None
            skill = await asyncio.to_thread(self.skills.get, key, migrate=False)
            if skill:
                return {"name": skill.name, "state": skill.state.value, "description": skill.description[:400],
                        "revision": hash_text(skill.content), "excerpt": skill.content[:500], "source_references": skill_sources(skill)}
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
                            "revision": data["revision"], "excerpt": data["personality"][:400],
                            "source_references": [Reference("entity", (f"{kind}:{build_scope_id(adapter, base)}",)).key]
                            if kind in ("user", "group") else []}
        elif ref.kind == "message" or (ref.kind == "work" and key == scope):
            row_id = int(ref.parts[1])
            if ref.kind == "work":
                rows = await self.sqlite.recent_work(key, row_id=row_id)
                if rows and str(rows[0].ts_ns) == ref.parts[2] and rows[0].coverage != WorkCoverage.SUMMARY:
                    return rows[0].preview()
            else:
                row = await self._message(key, row_id)
                if row and hash_text(row["role"] + "\n" + row["content"]) == ref.parts[2]:
                    return {"source": "conversation", "scope": key, "role": row["role"],
                            "row_id": str(row_id), "excerpt": row["content"][:500]}
        return None
