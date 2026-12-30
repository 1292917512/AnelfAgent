"""补充回忆的有界渲染，按消费会话去重并保留来源标签。

模型可见：新对话确认的相关事实在预算紧张时优先呈现，超预算提示主动 recall。
Token 影响：新旧事实共享原有字符预算。
缓存影响：只更新动态尾部，能追加时保留原有顺序。
"""

from collections.abc import Callable
from dataclasses import dataclass, replace

from core.context_provider import TextFitter
from core.sanitizer import sanitize_for_context

_HEADER = (
    "[系统注入·记忆召回·续] 与当前对话相关的补充资料"
    "（与此前注入的记忆已去重，仅作参考，不代表当前任务进程）："
)
_OVERFLOW = "\n（其余内容超出预算，可经 recall 主动获取）"
_SECTION = "\n▸ "
_ITEM = "\n  - "


@dataclass(frozen=True)
class RecallDelta:
    """待呈现的事实及其去重标识。"""

    section: str
    text: str
    result_id: str = ""
    snippet: str = ""
    edge_id: int | None = None
    content_key: str = ""
    access: tuple[int, int] | None = None


class RecallBuffer:
    """追加补充事实，并按需为最新用户输入腾出位置。"""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max(400, max_chars)
        self._body = ""
        self._section = ""
        self._overflow = False
        self.facts: list[RecallDelta] = []

    def append(self, delta: RecallDelta, *, allow_excerpt: bool = True) -> bool:
        """接纳完整事实；首条过长时保留有界摘录，未呈现的条目不入账。"""
        text = sanitize_for_context(delta.text).strip()
        if not text:
            return False
        heading = _SECTION + delta.section if delta.section != self._section else ""
        prefix = heading + _ITEM
        remaining = self.max_chars - len(_HEADER) - len(self._body) - len(prefix) - len(_OVERFLOW)
        if len(text) > remaining:
            self._overflow = True
            if not allow_excerpt or self._body or remaining < 80:
                return False
            text = text[:remaining - 1] + "…"
        self._body += prefix + text
        self._section = delta.section
        self.facts.append(replace(delta, text=text))
        return True

    def extend(self, incoming: list[RecallDelta], *, prioritize: bool) -> tuple["RecallBuffer", int]:
        """正常追加。新一轮证据放不下时，优先完整新事实，再按原顺序回填旧事实。"""
        previous = len(self.facts)
        added = sum(self.append(delta) for delta in incoming)
        if not prioritize or not previous or added == len(incoming):
            return self, added
        updated = RecallBuffer(self.max_chars)
        accepted = sum(updated.append(delta, allow_excerpt=False) for delta in incoming)
        if not accepted:
            return self, added
        for delta in self.facts[:previous]:
            updated.append(delta)
        updated._overflow |= self._overflow
        return updated, accepted

    def render(self) -> str:
        """返回整个轮次的补充记忆；空缓冲不产生注入。"""
        if not self._body:
            return ""
        return _HEADER + self._body + (_OVERFLOW if self._overflow else "")

    def text_fitter(self) -> TextFitter:
        """冻结当前候选，按原来顺序保留完整条目，长条目放不下时继续尝试较短的事实。"""
        facts = tuple(self.facts)

        def fit(budget: int, measure: Callable[[str], int]) -> str:
            remaining = budget - measure(_HEADER + _OVERFLOW)
            parts: list[str] = []
            section = ""
            for fact in facts:
                if remaining <= 0:
                    break
                heading = _SECTION + fact.section if section != fact.section else ""
                part = heading + _ITEM + fact.text
                cost = measure(part)
                if cost <= remaining:
                    parts.append(part)
                    section = fact.section
                    remaining -= cost
            return _HEADER + "".join(parts) + _OVERFLOW if parts else ""

        return fit

    def presented_facts(self, content: str) -> list[RecallDelta]:
        """精简后按区段与完整条目确认，避免仅凭短语出现在另一条事实中就记为已读。"""
        if content == self.render():
            return self.facts
        if not content.startswith(_HEADER):
            return [fact for fact in self.facts if fact.text == content]
        visible: set[tuple[str, str]] = set()
        for group in content.removeprefix(_HEADER).removesuffix(_OVERFLOW).split(_SECTION):
            section, *items = group.split(_ITEM)
            visible.update((section, item) for item in items)
        return [fact for fact in self.facts if (fact.section, fact.text) in visible]

    def filtered(self, keep: Callable[[RecallDelta], bool]) -> "RecallBuffer":
        """重建仍需呈现的事实，释放重复项的预算并保留原有省略提示。"""
        result = RecallBuffer(self.max_chars)
        for delta in self.facts:
            if keep(delta):
                result.append(delta)
        result._overflow |= self._overflow
        return result
