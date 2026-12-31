"""从有来源的用户原话中提取关系候选，画像维护和自动捕获共用同一套证据校验。

模型可见：单次提取只读编号原话，不带聊天工具、实时通知或反思链。
Token 影响：最多使用最近 40 行中的 6000 字符，优先保留最新原文。
缓存影响：提取使用独立的轻量模型请求，不修改主对话前缀。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Awaitable, Callable
from typing import Any, Dict, List

from agent.llm.response_parsing import parse_internal_array
from core.log import log
from core.tags import tag_label

from .store import GraphStore, parse_node_key
from .verification import message_source_key

_MAX_CANDIDATES = 10
_MAX_MATERIAL_CHARS = 6000
_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)

_RELATION_EXTRACT_PROMPT = """\
请从以下对话记录中提取实体之间的结构化关系事实，输出 JSON 数组。

## 当前实体
{entity}（节点标识：{entity_key}）

## 输出格式（只输出 JSON 数组，不要输出任何其他内容）
[
  {{
    "subject": "主体节点标识",
    "predicate": "关系类型",
    "object": "客体节点标识",
    "symmetric": false,
    "strength": 0.7,
    "source_index": 0,
    "evidence": "来自该消息的连续原文引用，不改写、不概括",
    "subject_label": "主体称呼（可选）",
    "object_label": "客体称呼（可选）"
  }}
]

## 节点标识规则
- 当前实体：{entity_key}
- 按每条原文的实际来源区分不同频道。消息标签 [uid:xxx] 对应 user:来源频道:xxx，缺省频道为 {adapter}
- 无法确定 uid 的人物（只提到名字）：person:名字
- 事物/话题/作品等概念：topic:名称（如 topic:火锅）

## 关系类型参考
人物关系：家人/朋友/同事/同学/恋人/上下级/师生；通用关系：喜欢/讨厌/属于/参与/擅长/使用/位于。
对称关系（朋友/同事/同学等）symmetric 填 true；单向关系（喜欢/属于等）填 false。

## 抽取原则（必须遵守）
1. 只提取对话中有明确依据的关系，禁止推测；拿不准的一律不输出
2. source_index 填材料中的消息序号，evidence 必须是该条消息的连续原文引用
   玩梗、反话、假设、转述和有争议的说法不能当作已证实事实
3. strength 只表示提取评分，不代表真实或已核验；系统将全部结果保存为待核验候选
4. 没有关系事实时输出空数组 []
5. 最多输出 {max_items} 条，优先重要关系

## 对话记录
{material}
"""


def parse_relation_candidates(
    raw: str, *, max_items: int = _MAX_CANDIDATES, require_array: bool = False,
) -> List[Dict[str, Any]]:
    """内部任务区分空数组与无效输出，历史文本允许从说明中取出数组。"""
    if require_array:
        items = parse_internal_array(raw)
    else:
        match = _JSON_ARRAY_RE.search(raw or "")
        if not match:
            return []
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []

    candidates: List[Dict[str, Any]] = []
    for item in items[:max_items]:
        if not isinstance(item, dict):
            continue
        subject = str(item.get("subject", "")).strip()
        predicate = str(item.get("predicate", "")).strip()
        obj = str(item.get("object", "")).strip()
        evidence = str(item.get("evidence", "")).strip()
        if any(not isinstance(item.get(key), str) for key in ("subject", "predicate", "object", "evidence")):
            continue
        if not (subject and predicate and obj and evidence):
            continue
        try:
            parse_node_key(subject)
            parse_node_key(obj)
        except ValueError:
            continue
        try:
            strength = float(item.get("strength", 0.7))
        except (TypeError, ValueError):
            strength = 0.7
        if not math.isfinite(strength):
            continue
        candidates.append({
            "subject": subject,
            "predicate": predicate,
            "object": obj,
            "symmetric": item.get("symmetric") is True,
            "source_index": item.get("source_index"),
            "strength": max(0.0, min(1.0, strength)),
            "evidence": evidence,
            "subject_label": str(item.get("subject_label", "")).strip(),
            "object_label": str(item.get("object_label", "")).strip(),
        })
    return candidates


def build_extract_prompt(entity_desc: str, entity_key: str, adapter: str, material: str) -> str:
    """组装关系抽取 prompt（对话材料按字符上限截断）。"""
    return _RELATION_EXTRACT_PROMPT.format(
        entity=entity_desc,
        entity_key=entity_key,
        adapter=adapter or "unknown",
        material=material[:_MAX_MATERIAL_CHARS],
        max_items=_MAX_CANDIDATES,
    )


def _excerpts(conversation: list[dict[str, Any]]) -> list[tuple[int, str, str]]:
    """最近原话优先；返回实际可见的文字范围，提交时也只认同一范围内的证据。"""
    excerpts: list[tuple[int, str, str]] = []
    remaining = _MAX_MATERIAL_CHARS
    for index in reversed(range(max(0, len(conversation) - 40), len(conversation))):
        msg = conversation[index]
        content = msg.get("content")
        if msg.get("role") != "user" or not isinstance(content, str) or not content.strip():
            continue
        source = msg.get("scope_key")
        prefix = tag_label("source_index", str(index)) + (f" ({source}) " if source else " ")
        available = remaining - len(prefix)
        text = content.strip()
        if available <= 0 or (excerpts and len(text) > available):
            break
        excerpts.append((index, prefix, text[:available]))
        remaining = available - len(text) - 1
        if remaining <= 0:
            break
    return excerpts[::-1]


def render_material(conversation: list[dict[str, Any]]) -> str:
    """保留用户原话的真实行序号、频道与发言人。"""
    return "\n".join(prefix + text for _, prefix, text in _excerpts(conversation))


async def extract_relation_candidates(
    conversation: list[dict[str, Any]], *, entity: str, entity_key: str, adapter: str,
    generate: Callable[[str], Awaitable[str]],
) -> list[dict[str, Any]]:
    """只提取，不持有来源锁。由调用方在提交时复核原文与归属。"""
    material = render_material(conversation)
    if len(material) < 30:
        return []
    raw = await generate(build_extract_prompt(entity, entity_key, adapter, material))
    return parse_relation_candidates(raw, require_array=True)


async def store_relation_candidates(
    graph: GraphStore, candidates: list[dict[str, Any]], conversation: list[dict[str, Any]], entity_key: str,
) -> int:
    """统一验证自动提取的原始引用并保存候选，心跳与自动捕获共用。"""
    stored = 0
    visible = {index: text for index, _, text in _excerpts(conversation)} if candidates else {}
    for cand in candidates:
        index = cand["source_index"]
        if type(index) is not int or index not in visible or cand["evidence"] not in visible[index]:
            continue
        source = conversation[index]
        content = source["content"]
        identity = source.get("id") or source.get("message_id")
        origin = source.get("scope_key") or entity_key
        evidence_source = {"key": message_source_key(origin, identity, content), "entity": origin,
                           "message_id": identity,
                           "source_index": index, "role": "user", "quote": cand["evidence"]}
        try:
            await graph.add_relation(
                cand["subject"], cand["predicate"], cand["object"],
                subject_label=cand["subject_label"], object_label=cand["object_label"],
                symmetric=cand["symmetric"], strength=cand["strength"],
                evidence=cand["evidence"], origin="heartbeat_extract", evidence_sources=[evidence_source],
            )
            stored += 1
        except ValueError as exc:
            log(f"关系候选落库跳过: {cand.get('predicate')} -> {exc}", "DEBUG", tag="心跳")
    return stored
