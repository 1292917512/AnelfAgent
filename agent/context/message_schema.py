"""内部消息契约与发送边界规整层（参考 Mini-Agent schema + 提供商转换层思路）。

背景：发送边界的修补逻辑历史上散落多处——
- normalize_roles：中途 system 注入转 user
  （anthropic 协议会把任意位置的 system 消息抽离到 system 参数顶部，
  不转换则中途纠正/反馈全部脱离上下文位置）
- ContextAssembly 构建末尾：尾部 assistant 转 user（prefill 400）

本模块将两类修补收拢为单一入口 normalize_for_send()，任何新的发送边界
规则只加在这里；并用 pydantic 模型定义内部消息契约（文档化 + 可校验）。

上下文组装全程保持 dict（litellm 线格式即 dict，零转换成本，提供商差异
由 litellm 在 API 边界吸收）；ChatMessage 等模型用于构造、校验与测试。

Model Experience:
- 模型看到什么：带工具请求保留模型返回的原生推理文本或详情；签名思考块和 Responses 原生输出项随执行链回传。
- token 影响：按原始长度增加轮内输入，无工具请求省去推理文本与详情。
- 缓存影响：仅追加动态执行链，不修改稳定前缀。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict

from agent.context.tool_pairing import ensure_tool_result_pairing as ensure_tool_result_pairing
from agent.context.tool_pairing import orphan_tool_call_ids as orphan_tool_call_ids
from core.tags import etag_all

if TYPE_CHECKING:
    from agent.llm.types import ChatResult


class FunctionCall(BaseModel):
    """工具调用的函数部分。"""

    model_config = ConfigDict(extra="allow")

    name: str = ""
    arguments: Any = ""


class ToolCall(BaseModel):
    """一次工具调用（OpenAI function-calling 线格式）。"""

    model_config = ConfigDict(extra="allow")

    id: str = ""
    type: str = "function"
    function: FunctionCall = FunctionCall()


class ChatMessage(BaseModel):
    """内部消息契约：上下文组装各阶段传递的消息结构。

    content 为 str 或 block 列表（视觉图片等）；reasoning_details /
    thinking_blocks / cache_control 等提供商扩展字段经 extra="allow" 透传。
    """

    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = ""
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """导出为线格式 dict（None 字段省略，扩展字段保留）。"""
        return self.model_dump(exclude_none=True)

    # ---- 构造辅助 ----

    @classmethod
    def system(cls, content: str, **extra: Any) -> "ChatMessage":
        return cls(role="system", content=content, **extra)

    @classmethod
    def user(cls, content: Any, **extra: Any) -> "ChatMessage":
        return cls(role="user", content=content, **extra)

    @classmethod
    def assistant(cls, content: Any = "", **extra: Any) -> "ChatMessage":
        return cls(role="assistant", content=content, **extra)

    @classmethod
    def tool_result(cls, tool_call_id: str, content: str, **extra: Any) -> "ChatMessage":
        return cls(role="tool", content=content, tool_call_id=tool_call_id, **extra)


def validate_messages(messages: List[Dict]) -> List[Dict]:
    """按契约校验消息列表（结构非法时抛 ValidationError），返回规范化 dict。

    发送路径默认不逐条校验（大上下文性能考虑），供测试与调试使用。
    """
    return [ChatMessage.model_validate(m).to_dict() for m in messages]


def normalize_roles(messages: List[Dict]) -> List[Dict]:
    """角色归一：头部连续 system 块之后的 system 消息统一转为 user。

    头部 system 块（stable/context 提示词分层）保持不变，供 Anthropic 前缀缓存复用；
    中途的 system 注入（纠正提示/执行反馈/执行上下文/历史元消息）转为 user 角色——
    anthropic 协议端点会把任意位置的 system 消息抽离到 system 参数顶部，
    不转换则中途反馈全部脱离上下文位置；OpenAI 兼容端点对 user 角色注入同样兼容。
    内容与顺序不变，不产生消息丢失。
    """
    normalized: List[Dict] = []
    head_system = True
    for msg in messages:
        if msg.get("role") != "system":
            head_system = False
            normalized.append(msg)
        elif head_system:
            normalized.append(msg)
        else:
            normalized.append({**msg, "role": "user"})
    return normalized


def fix_trailing_assistant(messages: List[Dict]) -> List[Dict]:
    """尾部 prefill 修复：最后一条非 system 消息若是 assistant，转为 user。

    Anthropic 端点将末尾 assistant 视为 prefill（要求模型接着写），
    与工具调用/正常生成流程冲突时报 400。就地修复并返回同一列表。
    """
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if msg.get("role") == "system":
            continue
        if msg.get("role") == "assistant":
            messages[i] = {**msg, "role": "user"}
        break
    return messages


def fix_empty_tool_call_content(messages: List[Dict]) -> List[Dict]:
    """空 content 修复：带 tool_calls 的 assistant 消息空 content 置 None。

    模型只调用工具、无文本输出时 content 为 ""；anthropic 协议端点拒绝空
    文本块，litellm 会注入占位文本 "[System: Empty message content
    sanitised...]"——污染上下文且会被模型复述为用户可见的垃圾输出。
    content=None 时转换层只输出 tool_use 块，协议合法且零污染。
    """
    for i, msg in enumerate(messages):
        if (
            msg.get("role") == "assistant"
            and msg.get("tool_calls")
            and isinstance(msg.get("content"), str)
            and not msg["content"].strip()
        ):
            messages[i] = {**msg, "content": None}
    return messages


# 发送前剥离的内部元数据键（LLM 不可见）：
# - _layer：上下文分层标签（快照分类 / 缓存断点锚点用）
# - _source：系统注入消息的结构化来源标记（归因 / 审计用）
# - _sensitive_result：执行宿主标记的临时敏感结果（观测与持久化时隐藏原文）
INTERNAL_MESSAGE_KEYS = ("_layer", "_source", "_sensitive_result")


def normalize_for_send(messages: List[Dict]) -> List[Dict]:
    """发送边界统一规整：配对修复 + 角色归一 + 尾部 prefill 修复 + 空 content 修复。

    ModelInvoker.invoke 的唯一入口；新增发送边界规则只加在这里，
    不再散落到上下文组装各阶段。
    """
    # 剥离内部分类标签（上下文快照用，LLM 不可见）。
    # 注意必须非破坏式：llm_messages 与 ctx.base_messages 共享 dict 对象，
    # 原地 pop 会导致首轮发送后 base_messages 永久丢失分层标签（快照分类失真）
    stripped = [
        {k: v for k, v in m.items() if k not in INTERNAL_MESSAGE_KEYS}
        if any(k in m for k in INTERNAL_MESSAGE_KEYS) else m
        for m in messages
    ]
    return fix_empty_tool_call_content(
        fix_trailing_assistant(normalize_roles(ensure_tool_result_pairing(stripped)))
    )


# ------------------------------------------------------------------
# 消息内容判定与推理字段回传（纯函数叶子区）
# ------------------------------------------------------------------

# 真用户原话判定：经渠道到达的消息 content 以前缀元数据标签开头
# （[time:…][uid:…][name:…] 等，见 messages.everything.get_tag_list）。
# 机器生成的 user 角色消息（proactive 主动联系指令、自主操作提示、
# prefill 修复后被改写为 user 的 assistant 独白等）没有到达标签——
# 它们属于执行块而非用户原话。
_USER_ARRIVAL_TAGS = (
    "time", "uid", "name", "channel", "group_id", "session_id", "message_id",
)

# 平台事件不是用户原话，不进入未回复补回等“欠回复”语义。
_NON_CHAT_KINDS = ("event", "notification", "system")


def is_genuine_user_message(msg: Dict) -> bool:
    """判定 role=user 消息是否为真用户原话（渠道到达、带元数据标签）。"""
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if not isinstance(content, str) or not content:
        return False
    tags = dict(reversed(etag_all(content.lstrip(), prefix_only=True)))
    return (any(tag in tags for tag in _USER_ARRIVAL_TAGS)
            and "push" not in tags and tags.get("kind") not in _NON_CHAT_KINDS)


def preserve_reasoning_fields(msg: Dict[str, Any], result: "ChatResult",
                              tools_present: bool = False) -> None:
    """保留原生推理载体，不能把展示用的摘要或正文里的思考标签当作回传字段。"""
    raw = result.raw
    message: dict[str, Any] = {}
    if isinstance(raw, dict):
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            candidate = choices[0].get("message")
            if isinstance(candidate, dict):
                message = candidate

    details = result.reasoning_details or message.get("reasoning_details")
    blocks = result.thinking_blocks or message.get("thinking_blocks")
    output = result.responses_output
    fields: dict[str, Any] = {}
    if tools_present and details:
        fields["reasoning_details"] = details
    if blocks:
        fields["thinking_blocks"] = blocks
    if output:
        fields["responses_output"] = output
    if tools_present and not fields and (msg.get("content") or msg.get("tool_calls")):
        # 流式聚合没有 raw。非流式的展示文本可能来自 <think>，只取原字段。
        text = result.reasoning_content if raw is None else message.get("reasoning_content")
        if result.encrypted_content:
            fields["encrypted_content"] = result.encrypted_content
        elif isinstance(text, str) and text:
            fields["reasoning_content"] = text
    if fields and result.reasoning_origin:
        msg["_reasoning_origin"] = result.reasoning_origin
    msg.update(fields)
