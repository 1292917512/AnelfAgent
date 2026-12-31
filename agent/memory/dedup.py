"""写入去重：候选召回 + 判断平台裁决（store / skip / update）。

规则仅拦截正文与完整标签均相同的重复；近似文本可能包含地址、数值、否定和条件
的修订，必须经语义裁决，不能按文字重叠率丢弃。本模块负责语义裁决：

1. 候选召回：FTS（jieba 词级）+ 向量并行召回，按融合名次限量；
2. 判断段（agent/judgment 平台，Jev 原生或普通模型回退）：一次调用并行评判——
   关系三选一（novel/covered/evolution）+ skip/update 目标选择，必要答案不确定时按配置转普通模型复核；
3. 生成段：仅 update 需要合并文本时，经 light_llm 合成一次
   （store/skip 不需要文本合成）；
4. 判断/合成不可用或无候选时回退为直接写入（去重永远不阻塞写入路径）。

显式记忆、自动捕获、日期便签、任务结果和主动记忆共用候选目标的提交逻辑。

Model Experience：候选携带完整正文、身份与主题标签及记录时间，跨身份交判断模型裁决。
Token 影响：候选正文只在状态中出现一次；必要答案缺失或不确定时，允许的普通模型回退会再读取本批输入。
缓存影响：内部判断与合成不改主对话稳定前缀。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, NotRequired, Optional, TypedDict

from agent.judgment import (
    ChoiceAnswer,
    ChoiceQuestion,
    JudgmentError,
    JudgmentReport,
    Question,
    get_judgment_engine,
)
from agent.llm.reasoning import effort_field, normalize_effort
from core.config import (
    ConfigValueType,
    get_config,
    get_config_bool,
    get_config_float,
    get_config_int,
    register_configs_safe,
)
from core.log import log

from . import metrics
from .event_time import dedup_day, matches_event_day
from .memory_store import MemoryStore
from .memory_types import MemoryEntry
from .provenance import cancelled_capture_ids, merge_metadata

WriteAction = Literal["store", "skip", "update"]


class WriteDecision(TypedDict):
    """写入裁决。针对已有条目的裁决附上判断时看到的目标及版本。"""

    action: WriteAction
    target_id: NotRequired[int]
    expected_version: NotRequired[int]
    content: NotRequired[str]
    reason: NotRequired[str]


@dataclass(frozen=True, slots=True)
class RetainedDuplicate:
    """已校验目标版本并提交此次重复来源的回执。"""

    memory_id: int


async def light_llm(
    prompt: str, *, purpose: str = "轻量记忆", temperature: float | None = None, timeout: float = 120.0,
    reasoning_effort: str = "",
) -> str:
    """轻量一次性 LLM 调用（无工具、带模型回退），供提取/合成类内部任务使用。

    经 chat_with_fallback 流式通道调用：按空闲窗口判死（思考/输出中不计时，
    完全静默超 timeout 才超时），长思考模型不再被墙钟掐断。可经
    memory_light_model 指定专用轻量模型（检索规划在回复关键路径上，更快
    的模型直接降低召回延迟；不存在/停用回落默认主模型），未指定思考等级时经
    memory_judge_reasoning_effort 配置（空 = 跟随模型自身配置）。

    Model Experience:
    - 模型看到什么：无 prompt 层变化；仅通道（流式）与可选专用模型/思考档位。
    - token 影响：指定低思考档可显著省 token；流式本身不改用量。
    - 缓存影响：独立小请求，不触碰任何对话前缀层。
    """
    from agent.llm import get_llm_manager

    manager = get_llm_manager()
    client = None
    model_id = str(get_config("memory_light_model", "") or "").strip()
    if model_id:
        client = manager.get_enabled_client(model_id)
        if client is None:
            reason = "不存在" if manager.get_client(model_id) is None else "已停用"
            log(
                f"轻量内部模型配置失效: memory_light_model='{model_id}'（{reason}）；"
                "本次调用改用默认主模型及其回退链。请在配置中心重新选择已启用模型，或清空此项跟随默认模型。",
                "WARNING",
                tag="思维",
            )
    options: Dict[str, Any] = {}
    if temperature is not None:
        options["temperature"] = temperature
    effort = normalize_effort(reasoning_effort) or normalize_effort(get_config("memory_judge_reasoning_effort", ""))
    if effort:
        options["reasoning_effort"] = effort
    result = await manager.chat_with_fallback(
        [{"role": "user", "content": prompt}],
        options=options,
        client=client,
        purpose=f"memory_light_model/{purpose}",
        max_retries=1,
        timeout=timeout,
        stream=True,
    )
    finish = getattr(result, "finish_reason", "")
    if finish in {"length", "max_tokens", "content_filter", "incomplete", "error"}:
        raise ValueError(f"轻量模型输出未完成 (finish_reason={finish})")
    content = (result.content or "").strip()
    if not content:
        if getattr(result, "reasoning_content", ""):
            raise ValueError("轻量模型只返回了思考，缺少正文")
        raise ValueError("轻量模型未返回正文")
    return content


async def gather_dedup_candidates(
    store: MemoryStore,
    embedder: Any,
    content: str,
    *,
    activity_date: str | None = None,
) -> List[MemoryEntry]:
    """双路并行召回，按倒数名次融合限量；低向量分不排除 FTS 命中的事实演进。"""
    if not get_config_bool("memory_llm_dedup_enabled", True):
        return []
    limit: int = get_config_int("memory_dedup_candidate_limit", 8)
    if limit <= 0:
        return []
    vec_min: float = get_config_float("memory_dedup_vec_min_score", 0.45)

    async def text_lane() -> list[tuple[MemoryEntry, float]]:
        try:
            return await store.search_fts(content, limit=5)
        except Exception as exc:
            log(f"去重候选 FTS 召回失败: {exc}", "DEBUG", tag="记忆")
            return []

    async def vector_lane() -> list[tuple[MemoryEntry, float]]:
        if embedder is None or not store.can_search_vectors:
            return []
        try:
            vec = await embedder.embed_query(content)
            if vec:
                return await store.search_vector(vec, limit=5, min_score=vec_min)
        except Exception as exc:
            log(f"去重候选向量召回失败: {exc}", "DEBUG", tag="记忆")
        return []

    merged: Dict[int, MemoryEntry] = {}
    ranks: dict[int, float] = {}
    for lane in await asyncio.gather(text_lane(), vector_lane()):
        seen: set[int] = set()
        for rank, (entry, _score) in enumerate(lane, start=1):
            if not entry.id or entry.merge_blocked or entry.id in seen:
                continue
            if not matches_event_day(entry.metadata, activity_date):
                continue
            seen.add(entry.id)
            previous = merged.get(entry.id)
            if previous is None or entry.version > previous.version:
                merged[entry.id] = entry
            ranks[entry.id] = ranks.get(entry.id, 0.0) + 1.0 / (60 + rank)
    withdrawn = await cancelled_capture_ids(merged.values())
    ordered = sorted((key for key in merged if key not in withdrawn),
                     key=lambda key: (-ranks[key], -merged[key].timestamp, key))
    return [merged[key] for key in ordered[:limit]]


# ---------------------------------------------------------------------------
# 判断段（agent/judgment 平台）
# ---------------------------------------------------------------------------

# 关系三选一的选项语义（判断模型只看到选项名与描述，边界靠描述拉开）
_RELATION_CRITERIA: Dict[str, str] = {
    "novel": "与所有候选都不重复（不同事实或不同事件），应直接写入新记忆。"
    "同一句话涉及的 user:/group: 对象不同时，是不同人各自的事实，不是重复",
    "covered": "已被某条候选完整覆盖——同一事实且没有增加任何新信息"
    "（更简略的重述、子集表述也算覆盖），应放弃写入。"
    "不依赖说话人的通用事实在不同频道再次出现也算覆盖；覆盖不代表得到用户确认",
    "evolution": "是对某一条候选的更新、补充或修正（同一事实的新进展或更准确的表述），"
    "应合并进该候选，而不是新增一条造成矛盾或冗余",
}


def _candidate_previews(candidates: List[MemoryEntry]) -> List[Dict[str, Any]]:
    """候选项的结构化快照（判断 state 与选项描述共用同一预览口径）。

    候选以 1..N 序号标识而非真实记忆 id——长数字 id 在判断模型转述时
    易被抄写错（抄错即目标校验失败退化为新增重复）；序号映射在裁决
    返回前还原为真实 id，判断模型只接触短序号。
    """
    previews: List[Dict[str, Any]] = []
    for seq, entry in enumerate(candidates, start=1):
        recorded_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.timestamp))
        previews.append({"seq": str(seq), "recorded_at": recorded_at, "content": entry.content, "tags": entry.tags})
    return previews


def _build_judgment_questions(previews: List[Dict[str, Any]]) -> Dict[str, Question]:
    """关系和归属同批判断。只有覆盖或演进才需要目标。"""
    questions: Dict[str, Question] = {
        "relation": ChoiceQuestion(
            instructions="根据完整正文和涉及对象判断关系，不能只看共同前缀。记录时间不是事实发生时间；"
            "数字、地点、否定或条件的变化属于新信息，不能当作已覆盖。",
            criteria=dict(_RELATION_CRITERIA),
        ),
        "target": ChoiceQuestion(
            instructions="对照 state 中各候选的完整正文和标签，选择已完整覆盖新记忆或被它更新、补充、修正的候选序号。",
            criteria={
                **{p["seq"]: f"候选 {p['seq']}" for p in previews},
                "none": "没有候选覆盖新记忆，也没有候选被更新。仅主题相关时选此项",
            },
        ),
    }
    return questions


@dataclass(frozen=True, slots=True)
class _WritePlan:
    """当前答案支持的安全动作。必要信息不足时允许判断引擎复核。"""

    action: WriteAction
    target: MemoryEntry | None = None
    needs_review: bool = False


def _plan_write(
    report: JudgmentReport, targets: dict[str, MemoryEntry], *, threshold: float, task_result: bool,
) -> _WritePlan:
    """两个通道共用同一决策门槛，忽略对当前动作无影响的缺答。"""
    def choice(key: str) -> str | None:
        answer = report.answers.get(key)
        if not isinstance(answer, ChoiceAnswer) or answer.confidence < threshold:
            return None
        # 多选项时并列第一也可能达到集中度门槛，不能按选项顺序决定覆盖哪条记忆。
        peak = answer.probabilities.get(answer.choice)
        if peak is None or any(p >= peak for k, p in answer.probabilities.items() if k != answer.choice):
            return None
        return answer.choice

    if task_result:
        retention = choice("retention")
        if retention != "durable":
            return _WritePlan("skip", needs_review=retention != "execution_only")

    relation = choice("relation")
    if not targets or relation == "novel":
        return _WritePlan("store")
    target = targets.get(choice("target") or "")
    if relation not in ("covered", "evolution") or target is None or target.id is None:
        return _WritePlan("store", needs_review=True)
    return _WritePlan("skip" if relation == "covered" else "update", target)


async def _synthesize_merged_content(content: str, previous: str) -> str:
    """生成段：合成合并后的记忆文本（仅 update 需要；失败返回空串）。"""
    prompt = (
        "你是记忆系统的文本合并器。把下列记忆合并为一条完整、准确的表述"
        "。保留未被本次变更影响的事实、条件、时间、来源与不确定性，不为缩短文本遗漏信息。"
        "修正应取代被否定的旧说法；记录时间不等于事件时间，不能据此编造事件日期。"
        "AI 自述不等于已验证事实。只输出更新后的事实正文，不添加处理过程、编号和记录时间。\n\n"
        f"【新记忆】\n{content}\n\n【待合并的既有记忆】\n{previous}"
    )
    try:
        return await light_llm(prompt, purpose="写入去重·文本合并")
    except Exception as exc:
        log(f"合并文本合成失败: {exc}", "DEBUG", tag="记忆")
        return ""


async def judge_write(
    content: str,
    candidates: List[MemoryEntry],
    *,
    tags: Optional[List[str]] = None,
    task_result: bool = False,
) -> WriteDecision:
    """对一条新记忆做写入裁决；任务产出需先确认长期价值，判断失败不自动入库。

    判断段经 agent/judgment 平台（Jev 原生或普通模型回退）；仅 update 再经
    light_llm 合成合并文本。去重永远不阻塞写入路径。候选不做身份预过滤
    ——跨频道/跨人的相似内容由判断模型结合候选标签与新记忆标签裁决。
    多条互为片段的重复不做写入期合并（合并长文本稀释 embedding 语义），
    留给记忆整理任务按铁律 forget 收敛。
    """
    if not task_result and (not candidates or not get_config_bool("memory_llm_dedup_enabled", True)):
        return {"action": "store"}

    previews = _candidate_previews(candidates)
    targets = {p["seq"]: e for p, e in zip(previews, candidates, strict=True)}
    state: Dict[str, Any] = {
        "new_memory": content,
        "new_tags": list(tags or []),
        "candidates": previews,
    }
    questions = _build_judgment_questions(previews) if previews else {}
    if task_result:
        questions["retention"] = ChoiceQuestion(
            instructions="任务完成与否不决定长期记忆价值。判断完整产出是否包含以后仍有用的新事实或认知。",
            criteria={
                "durable": "包含明确的新事实、长期偏好、约定、实质事件或有依据的行为教训，值得进入长期记忆",
                "execution_only": "仅有执行状态、巡检无异常、跳过/等待、工具操作汇报或重复的自我要求，留在任务历史即可",
            },
        )
    fallback: WriteDecision = (
        {"action": "skip", "reason": "判断不可用；任务产出保留在执行历史摘要"} if task_result else {"action": "store"}
    )
    threshold = get_config_float("memory_dedup_min_confidence", 0.25)

    def plan(report: JudgmentReport) -> _WritePlan:
        return _plan_write(report, targets, threshold=threshold, task_result=task_result)

    try:
        report = await get_judgment_engine().judge(
            state, questions, accept_native=lambda r: not plan(r).needs_review,
            fallback_purpose="judgment_fallback_model/写入去重",
        )
    except JudgmentError as exc:
        log(f"记忆判断失败（{exc.cause.value}），采取 {fallback['action']}: {exc}", "DEBUG", tag="记忆")
        return fallback
    except Exception as exc:  # 判断引擎之外的意外同样不阻塞写入
        log(f"记忆判断异常，采取 {fallback['action']}: {exc}", "DEBUG", tag="记忆")
        return fallback

    result = plan(report)
    channel = report.protocol or report.source.value
    relation = report.answers.get("relation")
    detail = f"{relation.choice}, confidence={relation.confidence:.2f}" if isinstance(relation, ChoiceAnswer) else "无关系答案"
    if result.needs_review:
        detail += "，必要答案不足，保守处理"
    log(f"写入去重裁决 [{channel}/{report.model}]: {result.action} ({detail})", "DEBUG", tag="记忆")
    target = result.target
    if target is None or target.id is None:
        if result.action == "skip":
            return {"action": "skip", "reason": "任务执行记录不进入长期认知"}
        return {"action": "store"}
    if result.action == "skip":
        return {"action": "skip", "target_id": target.id, "expected_version": target.version}
    merged = await _synthesize_merged_content(content, target.content)
    if not merged:
        return {"action": "store"}
    return {
        "action": "update", "target_id": target.id, "expected_version": target.version,
        "content": merged, "reason": f"同一事实的演进，合并进候选 #{target.id}",
    }


async def commit_dedup_target(
    store: MemoryStore, decision: WriteDecision, content: str, tags: list[str], *,
    actor: str, metadata: dict[str, Any] | None = None,
) -> RetainedDuplicate | MemoryEntry | None:
    """提交裁决指向的已有条目。没有可提交的目标时由入口决定是否新增或仅保留执行历史。"""
    action = decision.get("action", "store")
    metrics.incr(f"write.dedup_llm_{action}")
    target = decision.get("target_id")
    version = decision.get("expected_version")
    if not target or not version:
        return None
    if action == "skip":
        if await store.retain_duplicate_origin(target, version, metadata or {},
                                               activity_date=dedup_day(tags, metadata or {})):
            return RetainedDuplicate(target)
    if action == "update":
        return await apply_update(
            store, target, str(decision.get("content") or content), tags,
            actor=actor, metadata=metadata, expected_version=version,
        )
    return None


async def apply_update(
    store: MemoryStore,
    target_id: int,
    merged_content: str,
    extra_tags: Optional[List[str]] = None,
    *,
    actor: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    expected_version: int | None = None,
) -> Optional[MemoryEntry]:
    """应用更新，拒绝覆盖判断期间已改变的目标；调用方保留新事实并单独写入。"""
    target = await store.get(target_id)
    if target is None or target.merge_blocked or (expected_version is not None and target.version != expected_version):
        return None
    if not matches_event_day(target.metadata, dedup_day(extra_tags or [], metadata or {})):
        return None
    if await cancelled_capture_ids([target]):
        return None
    merged_tags = list(dict.fromkeys(target.tags + extra_tags)) if extra_tags else target.tags

    merged_metadata = merge_metadata(target.metadata, metadata or {})
    if target.content == merged_content and merged_tags == target.tags and merged_metadata == target.metadata:
        # 内容与标签均无变化：无变化的 update 会空转审计并触发
        # cognee 投影重跑，是记忆写入风暴的主要来源之一
        return target
    target.content = merged_content
    target.tags = merged_tags
    target.metadata = merged_metadata
    # 正文变化时 Store 统一失效旧向量并唤醒后台回填
    ok = await store.update(target, actor=actor, expected_version=target.version)
    if not ok:
        return None
    return target


_DEDUP_CONFIGS = {
    "memory/dedup": {
        "memory_llm_dedup_enabled": {
            "description": "规则判重后是否再经语义裁决（store/skip/update）",
            "default": True,
        },
        "memory_dedup_candidate_limit": {
            "description": "判重裁决的最大候选条数",
            "default": 8,
            "advanced": True,
            "unit": "条",
        },
        "memory_dedup_vec_min_score": {
            "description": "向量候选的最低相似度",
            "default": 0.45,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_dedup_min_confidence": {
            "description": "判重所需答案的最低置信度。低于门槛时按判断回退设置尝试普通模型复核，仍不确定则不覆盖原记忆。0 表示不限制置信度。",
            "default": 0.25,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_light_model": {
            "title": "记忆轻量模型",
            "description": "用于画像维护、关系提取、自动捕获、去重合并文本、检索规划、日期便签归档与反思处理。留空或指定模型不可用时跟随默认主模型。Cognee 抽取模型单独设置。",
            "default": "",
            "value_type": ConfigValueType.MODEL,
            "advanced": True,
        },
        "memory_judge_reasoning_effort": {
            "description": "裁决/提取类内部调用的思考等级（检索规划、合并文本合成、自动捕获提取、关系抽取）：轻量任务通常无需深度思考，低档省时省 token（模型不支持思考时自动忽略）；空 = 跟随模型自身配置",
            "default": "",
            **effort_field(model_key="memory_light_model"),
        },
    },
}

register_configs_safe(_DEDUP_CONFIGS)
