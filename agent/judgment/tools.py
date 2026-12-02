"""判断工具 — AI 的结构化评判入口（group="judgment"）。

把"需要模型拍板的判断"从聊天生成中分离出来：AI 设计窄问题
（Choice 选择 / Score 评分 / Noul 是非 / Box 定位），引擎经原生判断通道
或普通模型回退通道并行评判，返回类型化答案 + 概率分布 + 置信度。
通道与阈值的治理参数走统一配置面（judgment/core 组）。

评判上下文三档供给（context_mode）：none（默认，显式传 state）/
conversation（注入当前会话最近消息）/ full（注入窗口全量 + 折叠摘要，
慎用）。state 与非 none 模式互斥。
"""
from __future__ import annotations

import json
from typing import Any, Literal

from agent.judgment.engine import get_judgment_engine
from agent.judgment.probes import ProbeCase
from agent.judgment.types import JsonValue, JudgmentError, parse_questions
from core.config import get_config_bool, get_config_int
from core.log import log
from core.tool_errors import ErrorCause, tool_error
from core.tool_registry import deferred_tool

#: 注入时单条消息的字符上限（长消息截断，防单条撑满护栏）
_MESSAGE_CHAR_CAP = 500

_CONTEXT_MODES = ("none", "conversation", "full")


@deferred_tool(name="list_judgment_models", group="judgment", source="mind.judgment",
               description="查看判断服务商、模型 ID 和默认模型；密钥脱敏。")
async def list_judgment_models() -> str:
    """读取与 Web 相同的判断模型目录。"""
    from agent.judgment.catalog import public_catalog
    from agent.judgment.health import judgment_health
    try:
        return json.dumps({**public_catalog(), "health": judgment_health.snapshot()}, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return tool_error(str(exc), cause=ErrorCause.CONFIG, retryable=False)


@deferred_tool(name="configure_judgment", group="judgment", source="mind.judgment", risk="CRITICAL",
               description="判断模型增删改：save_provider/save_model 保存，delete_provider/delete_model 删除，set_default 选首选，set_priority 用 config.model_ids 设置优先级（故障跳过、恢复回切）。",
               schema_extra={"config": {"type": "object", "properties": {
                   "name": {"type": "string"}, "base_url": {"type": "string"}, "api_key": {"type": "string"},
                   "protocol": {"enum": ["typesafe", "aliyun"]},
                   "supports_vision": {"type": "boolean"}, "supports_box": {"type": "boolean"},
                   "use_proxy": {"type": "boolean", "description": "服务商是否使用全局代理地址，默认 false（始终直连）"},
                   "provider_id": {"type": "string"}, "model": {"type": "string"},
                   "model_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 65},
                   "models": {"type": "object", "additionalProperties": {"type": "object", "properties": {
                       "model": {"type": "string"}, "name": {"type": "string"},
                       "supports_vision": {"type": "boolean"}, "supports_box": {"type": "boolean"}},
                       "required": ["model"], "additionalProperties": False}},
               }, "additionalProperties": False}})
async def configure_judgment(
    action: Literal["save_provider", "delete_provider", "save_model", "delete_model", "set_default", "set_priority"],
    identifier: str,
    config: dict[str, Any] | None = None,
) -> str:
    """原子修改判断目录，保存后下一次调用生效。

    Args:
        action: save_provider/delete_provider/save_model/delete_model/set_default/set_priority
        identifier: 服务商或模型 ID；set_default 空 ID 取消默认；set_priority 传空字符串
        config: save_provider 传 name、base_url、api_key、use_proxy、models（模型 ID 到 {model,name} 的字典）。
            use_proxy 默认 false（始终直连）；true 使用全局代理地址，推理与连接检查共用。
            Key 省略或掩码保留现值，空字符串清除；models 为服务商的完整定义。
            protocol 为 typesafe 或 aliyun。模型的 supports_vision 和 supports_box 分别开启图片和定位。
            save_model 传 provider_id、model、name 和所需能力，仅修改该模型
            set_priority 传 model_ids（按优先级排列，首个为默认，空数组关闭原生模型选择）
    """
    from agent.judgment.catalog import update_catalog
    try:
        return json.dumps(update_catalog(action, identifier, config), ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return tool_error(str(exc), cause=ErrorCause.CONFIG, retryable=False)


@deferred_tool(name="test_judgment_model", group="judgment", source="mind.judgment",
               description="默认仅 HEAD 检查连通性；inference=true 执行选定的文本、单图、多图或 Box 自检（消耗额度）。")
async def test_judgment_model(model_id: str = "", inference: bool = False, case: ProbeCase = "text") -> str:
    """执行连接检查；显式 inference 才运行模型测试。"""
    from agent.judgment.diagnostics import check_connection, test_inference
    result = await test_inference(model_id, case) if inference else await check_connection(model_id)
    return json.dumps(result, ensure_ascii=False)


def _judgment_enabled() -> bool:
    return get_config_bool("judgment_enabled", True)


async def _capture_scope_context(*, full: bool) -> str:
    """注入当前会话上下文：最近消息（conversation）或窗口全量+折叠摘要（full）。

    直读 sqlite（无折叠调度/水位副作用）；非会话 scope、无历史、读取失败
    均返回空串。字符护栏从最新往前保留；full 档折叠摘要在剩余预算内前置。
    """
    from agent.messages import build_scope_id, is_conversation_scope, parse_entity_scope
    from agent.mind.tool_activation import ToolActivationManager
    from agent.mind.tools.ports import mind_port

    scope = ToolActivationManager.current_scope()
    if not is_conversation_scope(scope) or not mind_port.bound:
        return ""
    scope_type, adapter, base_id, session_id = parse_entity_scope(scope)
    suffix = f"#{session_id}" if session_id and session_id != base_id else ""
    scope_id = build_scope_id(adapter, base_id, suffix)

    max_chars = get_config_int(
        "judgment_full_max_chars" if full else "judgment_context_max_chars",
        20000 if full else 4000,
    )
    try:
        data = mind_port.get().conversation_data
        sqlite = data.router.sqlite
        limit = data.max_size if full else get_config_int("judgment_context_messages", 6)
        if limit <= 0:
            return ""
        rows = await sqlite.fetch_conversation(
            scope_type=scope_type, scope_id=scope_id, limit=limit
        )
        summary_text = ""
        if full:
            from agent.storage.scope_migrate import resolve_summary_scope
            sum_type, sum_id = await resolve_summary_scope(sqlite, scope_type, scope_id)
            summary_row = await sqlite.get_conversation_summary(
                scope_type=sum_type, scope_id=sum_id
            )
            summary_text = str((summary_row or {}).get("summary") or "").strip()
    except Exception as exc:
        log(f"判断上下文注入读取失败: {exc}", "DEBUG", tag="判断")
        return ""

    lines: list[str] = []
    total = 0
    for row in reversed(rows):  # 字符护栏从最新往前保留
        text = str(row.get("content") or "").strip()
        if not text:
            continue
        if len(text) > _MESSAGE_CHAR_CAP:
            text = text[:_MESSAGE_CHAR_CAP] + "…"
        line = f"[{row.get('role', '?')}] {text}"
        if total + len(line) > max_chars and lines:
            break
        lines.append(line)
        total += len(line)
    lines.reverse()
    if full and summary_text:
        remaining = max_chars - total
        if remaining > 200:
            lines.insert(0, f"[对话摘要] {summary_text[:remaining]}")
    return "\n".join(lines)


@deferred_tool(
    group="judgment",
    tags=["always"],
    check_fn=_judgment_enabled,
    concurrency_safe=True,
    timeout=300.0,
    # 复杂参数的完整 wire schema（签名推导只到顶层类型）
    schema_extra={
        "questions": {
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["id", "type"],
                "properties": {
                    "id": {"type": "string", "description": "问题 ID（结果按此键返回，不发给模型）"},
                    "type": {"type": "string", "enum": ["choice", "score", "noul", "box"]},
                    "instructions": {"description": "评判指令（字符串或结构化对象）"},
                    "criteria": {
                        "description": "choice=选项名→描述字典；score=等级描述有序数组；"
                                       "noul={\"true\",\"false\"}（可选）"
                    },
                },
            },
        },
        "context_mode": {"enum": list(_CONTEXT_MODES)},
        "images": {"type": "array", "items": {"type": "string"}},
    },
)
async def judge(questions: list[dict[str, Any]], state: str = "", context_mode: str = "none",
                model_id: str = "", images: list[str] | None = None) -> str:
    """结构化判断：选择(choice)、评分(score)、是非(noul) 和图片定位(box) 可混合批量评判。

    适用场景：路由分派、风险/质量评分、条件核验、候选排序——任何
    "需要拍板但不需要生成文本"的环节。每题只问一个窄判断；复杂判断
    拆成独立问题并共用状态。

    Args:
        model_id: 判断模型 ID，留空按优先级自动回退；显式指定则只用该原生模型。通过 list_judgment_models 查询、configure_judgment 管理
        questions: 问题数组，每项 {"id", "type", "instructions", "criteria"}：
            id 自取（结果按此键返回，不发给模型）；
            type 为 choice/score/noul/box；box 指明目标和图片序号，返回归一化边界；
            instructions 为评判指令（字符串，需精确语义时可给结构化对象）；
            criteria 按题型：choice=选项名→描述字典（选项要互相拉开边界，
                列表可能不全覆盖时加 other 项）；score=等级描述的有序数组
                （Jev 至多 10 级，阿里 2~255 级）；noul 可省略，边界
                模糊时给 {"true": ..., "false": ...} 定义两侧语义
        state: 被评判的内容（纯文本，或 JSON 字符串——结构化内容的问题里
            可用 `字段路径` 引用嵌套数据）。与 context_mode 非 none 互斥
        images: 所有题目共享的有序图片列表，支持工作区路径、HTTP(S) URL 和图片 Data URL；
            题目可引用第一张、第二张图片。图片只会发往显式启用视觉的原生模型。
        context_mode: 评判上下文来源。none（默认）= 只评判显式传入的 state；
            conversation = 注入当前会话最近消息（评判用户意图/情绪/分派等
            对话内容的常态选择，不必把消息抄进 state）；
            full = 注入当前会话窗口全量消息 + 折叠摘要（**慎用**：输入
            token 成本高、长上下文稀释判断注意力，仅在判断确实依赖
            完整对话脉络时使用）

    返回 answers：每题含概率分布；choice/score 另有 confidence
    （分布集中度，峰值=1 均匀=0）——高置信可直接行动，低置信宜向用户
    确认或换更明确的选项描述重问。source 标记本次由 TypeSafe 原生
    还是普通模型回退通道作答；state_source 标记评判上下文来源
    （provided / auto_conversation / auto_full）。
    """
    if context_mode not in _CONTEXT_MODES:
        return tool_error(
            f"非法 context_mode: '{context_mode}'",
            cause=ErrorCause.PARAM,
            retryable=False,
            hint=f"可选值: {'/'.join(_CONTEXT_MODES)}",
        )
    try:
        parsed = parse_questions(questions)
    except JudgmentError as exc:
        return tool_error(str(exc), cause=exc.cause, retryable=exc.retryable)

    text = state.strip()
    if text and context_mode != "none":
        return tool_error(
            "state 与 context_mode 互斥：显式传入内容时 context_mode 须为 none",
            cause=ErrorCause.PARAM,
            retryable=False,
        )
    state_source = "provided"
    if not text and not (images and context_mode == "none"):
        if context_mode == "none":
            return tool_error(
                "缺少评判上下文：省略 state 时须用 context_mode 选择注入档位",
                cause=ErrorCause.PARAM,
                retryable=False,
                hint="传 state（文本或 JSON 字符串），或 context_mode=conversation/full 注入当前会话上下文",
            )
        text = await _capture_scope_context(full=context_mode == "full")
        state_source = "auto_full" if context_mode == "full" else "auto_conversation"
        if not text:
            return tool_error(
                f"当前会话上下文注入为空（context_mode={context_mode}）",
                cause=ErrorCause.PARAM,
                retryable=False,
                hint="需要在会话上下文中调用；评判非对话内容请显式传 state",
            )

    parsed_state: JsonValue = text
    if text.startswith(("{", "[")):
        try:
            parsed_state = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass

    try:
        report = await get_judgment_engine().judge(parsed_state, parsed, model_id=model_id, images=images)
    except JudgmentError as exc:
        hint = None
        if exc.cause == ErrorCause.CONFIG:
            hint = "通过 configure_judgment 配置服务商并选择默认模型，或开启 judgment_fallback_enabled"
        return tool_error(str(exc), cause=exc.cause, retryable=exc.retryable, hint=hint)
    return json.dumps(
        {
            "ok": True,
            **report.model_dump(mode="json"),
            "state_source": state_source,
        },
        ensure_ascii=False,
    )
