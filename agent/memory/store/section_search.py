"""将精确标签命中的便签小节作为已有文件召回轨的有界原文候选。

模型看到核对过的原文及行号，输出复用原有搜索数目与摘录预算。
无需向量或额外模型调用，只影响动态结果。
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from core.text_passage import select_passage

from ..note_references import Reference, note_citations
from ..note_snapshots import snapshot
from ..topic_conclusions import ConclusionPassage, mask_conclusions, topic_path
from .tokenizer import tokenize_for_query


def section_passages(root: Path, rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["path"]].append(row)
    terms = {word.casefold() for word in tokenize_for_query(query)}
    found = []
    for path, sections in grouped.items():
        note = snapshot(root, path, tuple(row["section"] for row in sections))
        if not note:
            continue
        for row in sections:
            start = row["section"]
            body = note.sections[start].rstrip("\n")
            if not body or note.revision != row["revision"]:
                continue
            text, claims = mask_conclusions(path, body, start)
            passage = select_passage(text, terms)
            refs = [ref for item in note_citations(body, topic=topic_path(path)) if (ref := Reference.parse(item.target))]
            provenance: dict[str, Any] = {"note_section_line": start, "note_heading": row["heading"]}
            files = list(dict.fromkeys(ref.key for ref in refs if ref.kind == "file"))
            if files:
                provenance["file_references"] = files[:2]
            folded = body.casefold()
            found.append({"id": f"{path}#L{start}", "path": path,
                          "start_line": start + text.count("\n", 0, passage.start),
                          "end_line": start + text.count("\n", 0, max(passage.start, passage.end - 1)),
                          "snippet": passage.text, "note_signature": note.signature, "provenance": provenance,
                          "note_references": tuple(dict.fromkeys(int(ref.parts[0]) for ref in refs if ref.kind == "memory"))[:4],
                          "note_conclusion": ConclusionPassage.select(passage.text, claims),
                          "tags": list(dict.fromkeys(ref.parts[0] for ref in refs if ref.kind == "tag")),
                          "score": 1 + sum(word in folded for word in terms)})
    return found
