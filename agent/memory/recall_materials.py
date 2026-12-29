"""组装已核验的召回材料，不调度检索，也不修改会话账本。

模型可见：固定规则、动态证据、近期背景与文件摘录按来源分区，相同出处只展示一次。
Token 影响：沿用各来源的摘录上限，未命中时用简短的背景说明代替检索引导。
缓存影响：永久块先于动态命中分配，查询命中同一规则时不改变前缀。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.log import log
from core.sanitizer import sanitize_for_context

from .memory_types import MemorySearchResult
from .probe_render import RecallDelta
from .recall_format import format_recall_line

if TYPE_CHECKING:
    from .graph.store import GraphStore


async def render_recall_blocks(
    results: list[MemorySearchResult], graph: GraphStore | None, nodes: dict[str, Any],
    *, retrieved: set[tuple[int, int]] | None = None,
) -> tuple[list[dict], list[RecallDelta]]:
    """将可见材料渲染成消息，并返回与正文对应的去重依据。"""
    facts: list[RecallDelta] = []
    pinned_lines: list[str] = []
    mem_lines: list[str] = []
    recent_lines: list[str] = []
    file_lines: list[str] = []
    reviewed: list[MemorySearchResult] = []
    pointers: dict[str, MemorySearchResult] = {}
    dated_pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    seen_references: set[str] = set()
    deduped = 0
    for r in results:
        reference = r.memory_reference()
        if reference and r.provenance.get("lookup_support") == "index":
            pointers[reference] = r
            continue
        key = r.content_key()
        if (key and key in seen) or (reference and reference in seen_references):
            deduped += 1
            continue
        if key:
            seen.add(key)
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
            "记忆", sanitize_for_context(line), reference or r.id, r.snippet, content_key=key,
            access=access if retrieved and access in retrieved else None,
        ))
        if r.source == "file":
            file_lines.append(line)
            continue
        if pinned:
            pinned_lines.append(line)
        elif recent:
            recent_lines.append(line)
        else:
            mem_lines.append(line)
            if r.provenance.get("lookup_support"):
                reviewed.append(r)
            if reference and r.provenance.get("via_memory_date") and (anchor := r.provenance.get("via_memory")):
                dated_pairs.append((anchor, reference))

    # 原文索引不占“已读”账本，同批已有正文时也不再展示指针。
    for ref, item in pointers.items():
        if ref not in seen_references:
            mem_lines.append(await format_recall_line(graph, item, nodes=nodes))

    if deduped:
        log(f"召回跨来源去重: 移除 {deduped} 条重复内容", "DEBUG", tag="思维")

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
    if mem_lines:
        dynamic_lines.append(
            "[系统注入·记忆召回] 以下为自动检索到的相关记忆，不代表当前任务进程，仅作参考"
            "（💡=检索命中，🔗=联想线索；用归属标注核对涉及谁，动作和时间以原文为准。"
            "近似姓名分列，合并身份须有别名依据。材料会话只指来源，投递看当前目标。"
            "逐字引用、因果和跨条关系须回读原件；只见直接原因时可用原文中的部件或对象补查上游。出处未记录时不要猜测。"
            "按 uid 区分发言者与涉及对象，勿张冠李戴。「私事」不外传）：\n"
            + "\n".join(mem_lines)
        )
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
    if recent_lines:
        dynamic_lines.append(
            "[系统注入·近期背景] 仅按时间补充，未核实与本题相关性。请核对归属、原文和时间，私事不外传。\n"
            + "\n".join(recent_lines)
        )
    if file_lines:
        dynamic_lines.append(
            "[系统注入·知识检索] 以下为便签文件检索结果：\n"
            + "\n".join(file_lines)
        )
    if dynamic_lines:
        messages.append({
            "role": "system",
            "content": sanitize_for_context("\n\n".join(dynamic_lines)),
        })
    return messages, facts
