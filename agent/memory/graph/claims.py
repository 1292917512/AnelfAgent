"""核对拟置顶的正文是否重复主张图内关系，关系的事实状态由原图维护。

模型仅在正文同时提及已有关系的两个端点时，判断这段话是否依赖两者的关系。
一次有界的独立判断只读拟写正文与其中出现的名称，不读取图中的证据或其他会话。
普通召回、主标签和不涉及关系的写入均无额外模型请求，工具回执不进入稳定前缀。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import aiosqlite

_MAX_PAIRS = 8
_ROUTES = {
    "relation": "正文断言、猜测或预设这两个对象的身份等同、归属、亲属、因果或其他关系，包括包装为规则的关系结论",
    "independent": "这些名称只是共同出现，正文的规则、亲历或事实无需假定两者存在某种关系就能成立",
    "unclear": "无法可靠分清这段正文是否依赖上述对象之间的关系",
}


class RelationClaimError(ValueError):
    """永久正文需要改走关系核验或重新检查所见依据。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _mention_bounds(text: str, name: str) -> tuple[int, int] | None:
    """返回首个完整名称的结束与末个名称的开始，用于判断两个提及能否彼此独立。"""
    left = r"(?<![A-Za-z0-9_-])" if name[0].isascii() and name[0].isalnum() else ""
    right = r"(?![A-Za-z0-9_-])" if name[-1].isascii() and name[-1].isalnum() else ""
    matches = re.finditer(left + re.escape(name) + right, text, re.IGNORECASE)
    first = next(matches, None)
    if first is None:
        return None
    return first.end(), max((match.start() for match in matches), default=first.start())


async def _mentioned_pairs(db: aiosqlite.Connection, content: str) -> tuple[tuple[str, str], ...]:
    """只返回原文中有独立提及的端点组合，不从频道、同名或名称包含关系推断身份。"""
    pairs = []
    bounds: dict[str, tuple[int, int] | None] = {}
    async with db.execute(
        """WITH names AS MATERIALIZED (
               SELECT id, CASE WHEN instr(lower(:text),lower(node_key))>0 THEN node_key ELSE label END AS name
               FROM graph_nodes WHERE archived=0 AND
                 (instr(lower(:text),lower(node_key))>0 OR (label<>'' AND instr(lower(:text),lower(label))>0))
           )
           SELECT DISTINCT min(s.name,o.name) AS a, max(s.name,o.name) AS b FROM names s
           CROSS JOIN graph_edges e ON e.subject_id=s.id CROSS JOIN names o ON o.id=e.object_id
           WHERE e.archived=0 AND lower(s.name)<>lower(o.name) ORDER BY a,b""",
        {"text": content},
    ) as cursor:
        async for a, b in cursor:
            for name in (a, b):
                if name not in bounds:
                    bounds[name] = _mention_bounds(content, name)
            left, right = bounds[a], bounds[b]
            if left and right and (left[0] <= right[1] or right[0] <= left[1]):
                pairs.append((a, b))
                if len(pairs) > _MAX_PAIRS:
                    break
    return tuple(pairs)


@dataclass(frozen=True, slots=True)
class PermanentClaimReview:
    """判断针对的正文和端点组合，提交前在同一写事务中复核。"""

    content: str
    pairs: tuple[tuple[str, str], ...]

    @classmethod
    async def prepare(cls, db: aiosqlite.Connection, content: str) -> PermanentClaimReview:
        pairs = await _mentioned_pairs(db, content)
        if pairs:
            from agent.judgment import ChoiceAnswer, ChoiceQuestion, JsonValue, JudgmentError, get_judgment_engine
            from agent.judgment.evidence import auto_input_budget, evidence_json

            state: dict[str, JsonValue] = {"content": content, "pairs": [[a, b] for a, b in pairs]}
            if len(pairs) > _MAX_PAIRS or len(evidence_json(state)) > auto_input_budget():
                raise RelationClaimError("请将要置顶的独立规则与涉及多个对象的关系分开记录")
            question = ChoiceQuestion(
                instructions="判断拟置顶的正文是否依赖任一对对象之间的关系。只判断记忆归属，不评判关系真假。",
                criteria=dict(_ROUTES),
            )
            try:
                result = await get_judgment_engine().judge(state, {"route": question})
            except JudgmentError as exc:
                raise RelationClaimError("关系归属判断暂不可用，永久正文未写入", retryable=exc.retryable) from exc
            answer = result.answers.get("route")
            if not (isinstance(answer, ChoiceAnswer) and answer.choice == "independent"
                    and (answer.selected_probability(_ROUTES) or 0) >= 0.8):
                raise RelationClaimError("未能确认正文独立于已有图关系，请在原关系上核验，或单独记录待验证的反思")
        return cls(content, pairs)

    async def validate(self, db: aiosqlite.Connection, content: str) -> None:
        if content != self.content or await _mentioned_pairs(db, content) != self.pairs:
            raise RelationClaimError("核对期间正文或相关图节点已变化，请基于当前材料重试", retryable=True)
