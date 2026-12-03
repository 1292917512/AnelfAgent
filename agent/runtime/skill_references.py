"""技能原件显式引用的只读反查。索引生命周期跟随已有技能目录版本。"""

from __future__ import annotations

from threading import Lock

from agent.memory.note_references import Reference, note_citations
from agent.skills.skill_store import Skill, SkillStore


def skill_sources(skill: Skill) -> list[str]:
    text = "\n".join([skill.description, *skill.trigger_patterns, skill.content])
    return list(dict.fromkeys([Reference("tag", (f"skill:{skill.name}",)).key,
                               *(item.target for item in note_citations(text))]))


class SkillReferences:
    def __init__(self, store: SkillStore) -> None:
        self.store = store
        self._version = -1
        self._incoming: dict[str, list[str]] = {}
        self._lock = Lock()

    def citing(self, targets: list[str], offset: int, limit: int) -> list[str]:
        with self._lock:
            version = self.store.version
            if self._version != version:
                incoming: dict[str, list[str]] = {}
                for skill in self.store.list_skills(migrate=False):
                    reference = Reference("skill", (skill.name,)).key
                    for key in skill_sources(skill):
                        incoming.setdefault(key, []).append(reference)
                self._incoming, self._version = incoming, version
            found = sorted({name for target in targets for name in self._incoming.get(target, ())})
            return found[offset:offset + limit]
