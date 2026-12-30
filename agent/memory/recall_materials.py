"""核验和组装召回材料，不调度检索或修改会话账本。

模型可见：固定规则、近期背景独立展示，记忆和文件按相关性穿插并保留来源。
Token 影响：去重后对主结果应用条数预算，关联与原文回查仍使用各自的上限。
缓存影响：永久块先于动态命中分配，查询命中同一规则时不改变前缀。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from core.sanitizer import sanitize_for_context

from .file_passages import compact_file_passages
from .hub import HUB_TAG
from .memory_types import MemorySearchResult
from .note_navigation import recheck_note_hits, resolve_note_links
from .probe_render import RecallDelta
from .provenance import visible_captures
from .recall_format import format_recall_line
from .recall_policy import ReadFailure, read_supplement, search_deadline

if TYPE_CHECKING:
    from .graph.store import GraphStore
    from .memory_store import MemoryStore


def _select(results: list[MemorySearchResult], limit: int | None) -> list[MemorySearchResult]:
    """过期原件和重复材料不占名额。固定规则、显式关联与查阅指针沿用独立预算。"""
    selected: list[MemorySearchResult] = []
    pointers: dict[str, MemorySearchResult] = {}
    seen: set[str] = set()
    references: set[str] = set()
    count = 0
    for hit in results:
        ref = hit.memory_reference()
        if ref and hit.provenance.get("lookup_support") == "index":
            pointers.setdefault(ref, hit)
            continue
        main = not (hit.provenance.get("pinned") or hit.provenance.get("associated"))
        if main and limit is not None and count >= limit:
            continue
        key = hit.content_key()
        if (key and key in seen) or (ref and ref in references):
            continue
        if key:
            seen.add(key)
        if ref:
            references.add(ref)
        count += int(main)
        selected.append(hit)
    selected.extend(item for ref, item in pointers.items() if ref not in references)
    return selected


async def verify_sources(
    store: MemoryStore, results: list[MemorySearchResult], *, deadline: float | None = None,
    on_error: ReadFailure | None = None,
) -> list[MemorySearchResult]:
    """检索和交付之间可能等待模型，按所见版本复核，绝不把旧评分转交给新正文。"""
    current = results
    if any(hit.file_signature is not None for hit in current):
        until = deadline
        if deadline is not None and any(hit.revision_key() for hit in current):
            until = search_deadline(asyncio.get_running_loop().time(), deadline)
        current = await read_supplement(
            recheck_note_hits(store, current), until,
            [hit for hit in current if hit.file_signature is None], "文件原文复核", on_error=on_error,
        )
    revisions = [hit.revision_key() for hit in current]
    if ids := list(dict.fromkeys(key[0] for key in revisions if key)):
        active = await read_supplement(store.active_revisions(ids), deadline, set(), "记忆修订复核", on_error=on_error)
        current = [hit for hit, key in zip(current, revisions, strict=True) if key is None or key in active]
    return await visible_captures(current, deadline=deadline, on_error=on_error)


async def prepare_materials(
    store: MemoryStore, results: list[MemorySearchResult], scope: str, *,
    limit: int | None = None, deadline: float | None = None,
) -> list[MemorySearchResult]:
    """按当前修订核实原文，先分配主结果名额，只有留下的便签才展开一跳引用。"""
    current = await verify_sources(store, [hit for hit in results if HUB_TAG not in hit.tags], deadline=deadline)
    current = _select(compact_file_passages(current), limit)
    if any(hit.note_references for hit in current):
        linked = await read_supplement(resolve_note_links(store, current, scope), deadline, [], "便签原文回读")
        if linked:
            current = _select([*current, *await visible_captures(linked, deadline=deadline)], None)
    return current


async def render_recall_blocks(
    results: list[MemorySearchResult], graph: GraphStore | None, nodes: dict[str, Any],
    *, retrieved: set[tuple[int, int]] | None = None,
) -> tuple[list[dict], list[RecallDelta]]:
    """将可见材料渲染成消息，并返回与正文对应的去重依据。"""
    facts: list[RecallDelta] = []
    pinned_lines: list[str] = []
    evidence: list[str] = []
    files = 0
    recent_lines: list[str] = []
    reviewed: list[MemorySearchResult] = []
    dated_pairs: list[tuple[str, str]] = []
    seen_references: set[str] = set()
    for r in results:
        reference = r.memory_reference()
        if reference and r.provenance.get("lookup_support") == "index":
            evidence.append(await format_recall_line(graph, r, nodes=nodes))
            continue
        if reference:
            seen_references.add(reference)
        pinned = r.provenance.get("pinned")
        recent = r.provenance.get("recent")
        marker = "🔗" if r.provenance.get("associated") else "💡"
        if pinned:
            marker = "📌"
        elif recent:
            marker = "🕒"
        line = await format_recall_line(graph, r, marker=marker, nodes=nodes)
        access = r.access_key() if not pinned and not recent else None
        facts.append(RecallDelta(
            "记忆", sanitize_for_context(line), reference or r.id, r.snippet, content_key=r.content_key(),
            access=access if retrieved and access in retrieved else None,
        ))
        if r.source == "file":
            evidence.append(line)
            files += 1
            continue
        if pinned:
            pinned_lines.append(line)
        elif recent:
            recent_lines.append(line)
        else:
            evidence.append(line)
            if r.provenance.get("lookup_support"):
                reviewed.append(r)
            if reference and r.provenance.get("via_memory_date") and (anchor := r.provenance.get("via_memory")):
                dated_pairs.append((anchor, reference))

    # 固定记忆与动态证据独立成块，避免本轮检索改变历史前缀。
    messages: list[dict] = []
    if pinned_lines:
        messages.append({
            "role": "system",
            "content": sanitize_for_context(
                "[系统注入·永久记忆] 以下为永久记忆（主人教导/既定规则），始终生效：\n"
                + "\n".join(pinned_lines)
            ),
        })
    dynamic_lines: list[str] = []
    if len(evidence) > files:
        header = (
            "[系统注入·记忆召回] 以下为自动检索到的相关记忆，不代表当前任务进程，仅作参考"
            "（💡=检索命中，🔗=联想线索；用归属标注核对涉及谁，动作和时间以原文为准。"
            "近似姓名分列，合并身份须有别名依据。材料会话只指来源，投递看当前目标。"
            "逐字引用、因果和跨条关系须回读原件；只见直接原因时可用原文中的部件或对象补查上游。出处未记录时不要猜测。"
            "按 uid 区分发言者与涉及对象，勿张冠李戴。「私事」不外传）：\n"
        )
        if files:
            header += "[系统注入·知识检索] 文件摘录按相关性穿插，以路径和行号核对原文。\n"
        dynamic_lines.append(header + "\n".join(evidence))
        for anchor, support in dated_pairs:
            if anchor in seen_references:
                dynamic_lines.append(f"原文回查链 {anchor} → {support}。回答原因时，先交代前一条的直接原因，再交代后一条能印证的上游原因；"
                                     "回答关系时沿中间对象核对两端。只问原因或关系时，省略日期与无关事件。"
                                     "若同时问日期，请按直接记述该事件的条目给出，不把另一条材料的日期借过来。")
        if reviewed:
            if any(hit.provenance.get("lookup_focus") == "cue" for hit in reviewed):
                dynamic_lines.append("本轮主题是既往事件的查阅线索，按原文回答具体经过。仅在另有明确的新事实或写入请求时记忆。")
            elif all(hit.provenance["lookup_support"] != "direct" for hit in reviewed):
                dynamic_lines.append("这批原文未确认所问对象和动作的取值。若补查也没有直接记录，明确回答该项未知，"
                                     "只按实际对象附上已知值。旁证无法证明相邻动作之间的推论，包括用「可能、暗示、相当于」表述的推测。")
    elif files:
        dynamic_lines.append("[系统注入·知识检索] 文件原文摘录\n" + "\n".join(evidence))
    if recent_lines:
        dynamic_lines.append(
            "[系统注入·近期背景] 仅按时间补充，未核实与本题相关性。请核对归属、原文和时间，私事不外传。\n"
            + "\n".join(recent_lines)
        )
    if dynamic_lines:
        messages.append({
            "role": "system",
            "content": sanitize_for_context("\n\n".join(dynamic_lines)),
        })
    return messages, facts
