"""从原文明示的专名和词项提取本地回查线索。名称匹配只用于选取待比对的原件。"""

from __future__ import annotations

import re

from .store.tokenizer import tokenize_for_query

_NAME = re.compile(r"\b[A-Z][\w-]+(?: [A-Z][\w-]+)+\b")
_QUOTED = re.compile(r'“([^”\n]{2,64})”|「([^」\n]{2,64})」|《([^》\n]{2,64})》|"([^"\n]{2,64})"')
_ROLE = re.compile(r"\bmy\s+([a-z][a-z-]{1,28})['’]s\b|我(?:的)?([\u4e00-\u9fff]{1,6}?)的", re.IGNORECASE)
WHY = re.compile(r"\bwhy\b|\bwhat caused\b|为什么|为何|原因|成因", re.IGNORECASE)
_CAUSAL_EDGE = re.compile(
    r"(?:caus(?:e[ds]?|ing)|block(?:s|ed)?|depend(?:s|ed)?|prevent(?:s|ed)?|trigger(?:s|ed)?|"
    r"lead[s]?|led|result(?:s|ed)?)(?:[ _-](?:by|on|to|from|in|of))?|导致|阻塞|依赖|触发|引起|造成", re.I)
_EXPLICIT_CAUSE = re.compile(r"\bbecause\b|\bdue to\b|因为|由于", re.I)
UNCERTAIN = re.compile(r"\b(?:not|never|maybe|possibly|might|could|whether|if)\b|n['’]t\b|猜测|怀疑|可能|并非|并不|不是|是否|如果", re.I)
_QUESTION_WORDS = frozenset("what which where when whose does did was were will have with from name called next the "
                            "什么 哪个 哪些 叫做 叫什么 名字 下一".split())


def question_terms(text: str) -> set[str]:
    return {w.casefold()[:8] for w in tokenize_for_query(text)
            if w.casefold() not in _QUESTION_WORDS and (len(w) >= 3 or not w.isascii())}


def role_attribute_matches(query: str, statement: str) -> bool:
    """关联第二份原件还须有题中属性或对应的命名、任务陈述。"""
    question = _ROLE.sub("", query)
    if question_terms(question) & question_terms(statement):
        return True
    if re.search(r"\bname\b|叫什么|名字", question, re.I):
        return bool(re.search(r"\b(?:called|named)\s+\S|名叫|取名|名字是", statement, re.I))
    return bool(re.search(r"\b(?:assignment|task|plan)\b|任务|计划", question, re.I)
                and re.search(r"\b(?:will|assigned|scheduled|tasked)\b|负责|将要|计划|安排", statement, re.I))


def graph_answers_question(query: str, anchor: str, support: str, predicates: tuple[str, ...]) -> bool:
    """确认路径涉及所问属性，因果问题要求路径或对应原句提供因果线索。"""
    terms = question_terms(WHY.sub("", query))
    if WHY.search(query):
        if not terms or not terms & question_terms(anchor):
            return False
        if predicates and all(_CAUSAL_EDGE.fullmatch(p.strip()) for p in predicates):
            return True
        for sentence in re.split(r"[.!?。！？\n]", support):
            if (cause := _EXPLICIT_CAUSE.search(sentence)) and not UNCERTAIN.search(sentence):
                if len(terms & question_terms(sentence[:cause.start()])) >= min(2, len(terms)):
                    return True
        return False
    return bool(terms & question_terms(support + " " + " ".join(predicates).replace("_", " ")))


def named_terms(text: str) -> set[str]:
    names = set(_NAME.findall(text))
    names.update(next(value for value in match.groups() if value) for match in _QUOTED.finditer(text))
    return names


def attribute_terms(text: str) -> set[str]:
    """保留中文词和较长的字母词干，供两段原文比较题中属性。"""
    return {w.casefold()[:8] for w in tokenize_for_query(text)
            if len(w) >= 5 or (not w.isascii() and len(w) >= 2)}


def role_apposition(query: str) -> re.Pattern[str] | None:
    """从提问者的所属关系找原文中的明确命名，例如「我的同事『小岚』」。"""
    match = _ROLE.search(query)
    if not match:
        return None
    if role := match[1]:
        return re.compile(rf"\b(?i:my|user['’]s)\s+(?i:{re.escape(role)})\s+([A-Z][a-zA-Z’-]+(?: [A-Z][a-zA-Z’-]+)*)\b")
    return re.compile(rf"我(?:的)?{re.escape(match[2])}[「『“]([^」』”\n]{{1,32}})[」』”]")
