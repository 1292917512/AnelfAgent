"""便签原稿的 Markdown 标题与围栏边界。行号从一开始。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

HEADING = re.compile(r"^(#{1,6})[ \t]+([^\n]+)", re.MULTILINE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def markdown_lines(lines: Iterable[str]) -> Iterator[tuple[int, str, bool]]:
    fence = ""
    for number, line in enumerate(lines, 1):
        marker = _FENCE.match(line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        yield number, line, not marker and not fence
