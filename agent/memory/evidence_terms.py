"""从原文明示的专名和词项提取本地回查线索。名称匹配只用于选取待比对的原件。"""

from __future__ import annotations

import re

from .store.tokenizer import tokenize_for_query

_NAME = re.compile(r"\b[A-Z][\w-]+(?: [A-Z][\w-]+)+\b")
_QUOTED = re.compile(r'“([^”\n]{2,64})”|「([^」\n]{2,64})」|《([^》\n]{2,64})》|"([^"\n]{2,64})"')
_ROLE = re.compile(r"\bmy\s+([a-z][a-z-]{1,28})['’]s\b|我(?:的)?([\u4e00-\u9fff]{1,6}?)的", re.IGNORECASE)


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
