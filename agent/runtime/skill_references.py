"""技能原件显式引用的只读反查。索引生命周期跟随已有技能目录版本。"""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from agent.memory.note_references import Reference, note_citations
from agent.skills.skill_store import Skill, SkillStore
from core.path import workspace_root


def dependencies(skill: Skill) -> list[str]:
    return [ref.key for kind, names in (("tool", skill.required_tools), ("mcp", skill.mcp_servers))
            for name in names if Reference.parse((ref := Reference(kind, (name,))).key)]


def skill_sources(skill: Skill, store: SkillStore) -> list[str]:
    root = Path(workspace_root()).resolve()
    directory = (store.skills_dir / skill.name).resolve()
    relative = directory.relative_to(root).as_posix() if directory.is_relative_to(root) else None
    text = "\n".join([skill.description, *skill.trigger_patterns, skill.content])
    return list(dict.fromkeys([Reference("tag", (f"skill:{skill.name}",)).key,
                               *(item.target for item in note_citations(text, relative_dir=relative))]))


class SkillReferences:
    def __init__(self, store: SkillStore) -> None:
        self.store = store
        self._version: tuple[int, int] | None = None
        self._incoming: dict[str, list[str]] = {}
        self._lock = Lock()

    def citing(self, targets: list[str]) -> list[str]:
        with self._lock:
            version = self.store.reference_version
            if self._version != version:
                incoming: dict[str, list[str]] = {}
                for skill in self.store.list_skills(migrate=False):
                    reference = Reference("skill", (skill.name,)).key
                    for key in (*skill_sources(skill, self.store), *dependencies(skill)):
                        incoming.setdefault(key, []).append(reference)
                        ref = Reference.parse(key)
                        if ref and ref.location != key:
                            incoming.setdefault(ref.location, []).append(reference)
                self._incoming, self._version = incoming, version
            return sorted({name for target in targets for name in self._incoming.get(target, ())})
