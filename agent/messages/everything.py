"""消息身份、会话归属与平台元数据渲染。

模型看到系统生成的真实来源标签，换行后的外部正文不参与身份解析。
Token：有群名、定向依据、引用或显著投递延迟时增加短标签，正常到达不重复显示时间。
缓存：仅影响新消息的会话层，不改稳定前缀和既有历史。
"""

from __future__ import annotations

import time
from enum import Enum
from typing import List, Optional, Union
from urllib.parse import quote, unquote

from pydantic import BaseModel, Field, PrivateAttr

from agent.llm.reply_reasoning import ReplyPreference
from agent.llm.types import ImageContent
from agent.memory.recall_policy import RecallPolicy
from agent.messages.revision import MessageRevision
from core.tags import (
    Tag,
    format_time,
    get_time_tag,
    group_id_tag,
    kind_tag,
    name_tag,
    reply_to_tag,
    tag_label,
    time_tag,
    to_me_tag,
    uid_tag,
)


class CharType(str, Enum):
    """角色类型。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class MsgType(str, Enum):
    """消息字典 key。"""

    ROLE = "role"
    CONTENT = "content"


class Nothing(BaseModel):
    """最小消息基类（仅包含文本与角色）。"""
    model_config = {"arbitrary_types_allowed": True}

    char_type: Optional[CharType] = None
    text_content: str = ""

    def get_agent_dic(self) -> dict:
        if self.char_type is None:
            return {MsgType.CONTENT.value: self.__str__()}
        return {MsgType.ROLE.value: self.char_type.value, MsgType.CONTENT.value: self.__str__()}

    def __str__(self) -> str:
        return self.text_content


class Everything(Nothing):
    """带 uid 的输入/输出消息。"""

    uid: Optional[Union[int, str]] = 0
    images: List[ImageContent] = Field(default_factory=list)
    media_segments: list = Field(default_factory=list)
    tag_list: list[Tag] = Field(default_factory=lambda: [name_tag, uid_tag])
    adapter_key: str = ""
    adapter_message_id: str = ""
    session_id: str = ""
    reply_to_id: str = ""
    reply_content: str = ""
    trigger_mind: bool = True
    reply_reasoning: ReplyPreference | None = Field(default=None, exclude=True)
    recall_policy: RecallPolicy | None = Field(default=None, exclude=True)
    # 消息类别（chat/notification/event/system，对应 MessageKind）：
    # 非 chat 时在历史文本渲染 [kind:xxx] 标签，区分平台推送与真人聊天
    message_kind: str = "chat"
    # 消息到达时间（纳秒）：构造即到达，时间标签与对话历史入库均以它为准，保证时序
    created_ts_ns: int = Field(default_factory=time.time_ns)
    source_ts_ns: int = 0
    addressed_by: str = ""
    revision: MessageRevision | None = None
    _conversation_row_id: int = PrivateAttr(default=0)
    _reply_input_ids: frozenset[int] = PrivateAttr(default=frozenset())
    # 认领与快照可能剔除已撤回来信，只为实际交付给本轮的行计算等待。
    _reply_direct_arrivals: dict[int, int] = PrivateAttr(default_factory=dict)
    # 仅在队列出队到原子认领之间保留，按新到旧排列。None 表示该条主动跟随路由。
    _reply_choices: tuple[tuple[int, ReplyPreference | None], ...] = PrivateAttr(default=())
    _reply_recovered: bool = PrivateAttr(default=False)
    _received_ns: int = PrivateAttr(default=0)
    _queued_ns: int = PrivateAttr(default=0)
    _trace_message_id: str = PrivateAttr(default="")
    _trace_input_preview: str = PrivateAttr(default="")

    @property
    def scope_type(self) -> str:
        """返回 scope 类型：'user' 或 'group'。"""
        return "user"

    @property
    def scope_id(self) -> str:
        """返回 scope 标识（``{adapter}:{uid}`` 形式，含子会话后缀）。

        adapter 维度隔离不同频道的同号实体（如 QQ uid 与 WebUI uid 碰撞）；
        adapter_key 缺失时退化为裸 base id，保证兜底路径可用。
        """
        return build_session_scope_id(self.adapter_key, str(self.uid), self.session_id)

    @property
    def entity_scope(self) -> str:
        """返回 'user_qq:123' / 'group_qq:456' / 'user_webui:web_user#chat_id' 格式的实体 scope。

        直接基于 ``scope_id``（已含 adapter 前缀与 ``session_id`` 后缀）构造，保证一致性。
        """
        return f"{self.scope_type}_{self.scope_id}"

    def set_text_content(self, content: str) -> None:
        """设置原始正文；外部文本不能声明自身已经携带可信元数据。"""
        self.text_content = content

    def get_text_content(self) -> str:
        return self.text_content

    _tag_field_map: dict[str, str] = {
        "channel": "adapter_key",
        "name": "user_name",
        "message_id": "adapter_message_id",
        "reply_to": "reply_to_id",
    }

    def get_tag_list(self) -> str:
        text_tags = kind_tag.generate_label(self.message_kind) if self.message_kind and self.message_kind != "chat" else ""
        for tag in self.tag_list:
            tag_name: str = tag.get_tag_name()
            if tag_name == time_tag.get_tag_name():
                text_tags += get_time_tag(self.created_ts_ns)
                if self.source_ts_ns and (self.revision or abs(self.source_ts_ns - self.created_ts_ns) >= 30_000_000_000):
                    text_tags += tag_label("sent_at", format_time(self.source_ts_ns))
                if self.revision:
                    text_tags += self.revision.header()
                if self.addressed_by:
                    text_tags += tag_label("addressed_by", self.addressed_by)
            elif tag_name == reply_to_tag.get_tag_name():
                text_tags += self._render_reply_to_label()
            elif tag_name == to_me_tag.get_tag_name():
                text_tags += self._render_to_me_label()
            else:
                field = self._tag_field_map.get(tag_name, tag_name)
                val = getattr(self, field, None)
                if val is not None and val != "":
                    text_tags += tag.generate_label(str(val))
        return text_tags

    def _render_to_me_label(self) -> str:
        """渲染 [to_me:1] 标记：群聊明确点名或回复本人时出现。"""
        if not bool(getattr(self, "to_me", False)):
            return ""
        return tag_label(to_me_tag.get_tag_name(), "1")

    def _render_reply_to_label(self) -> str:
        """渲染 [reply_to:xxx] 标签及引用预览（压缩空白后截取前 200 字符）。"""
        if not self.reply_to_id:
            return ""
        header = tag_label(reply_to_tag.get_tag_name(), str(self.reply_to_id))
        preview = " ".join((self.reply_content or "").split()).strip()
        if preview:
            header = f"{header}\n引用内容：{preview[:200]}"
        return header

    def __str__(self) -> str:
        header = self.get_tag_list()
        separator = "\n" if header and self.text_content and not header.endswith("\n") else ""
        return header + separator + self.text_content


class EverythingGroup(Everything):
    """带 group_id 的输入/输出消息。"""

    group_id: Union[int, str] = 0
    tag_list: list[Tag] = Field(default_factory=lambda: [name_tag, uid_tag, group_id_tag])

    @property
    def is_group_scope(self) -> bool:
        """是否为有效群聊 scope（group_id 非空非零）。"""
        return self.group_id not in (0, "0", "", None)

    @property
    def scope_type(self) -> str:
        return "group" if self.is_group_scope else "user"

    @property
    def scope_id(self) -> str:
        """群聊以 group_id 为基，私聊回退 uid；统一带 adapter 前缀与子会话后缀。"""
        base = str(self.group_id) if self.is_group_scope else str(self.uid)
        return build_session_scope_id(self.adapter_key, base, self.session_id)


def build_scope_id(adapter: str, base_id: str, session_suffix: str = "") -> str:
    """构造 scope_id：``{adapter}:{base_id}{session_suffix}``。

    adapter 为空时退化为 ``{base_id}{session_suffix}``（旧格式，兜底路径）。
    已解析的存储后缀按原样保留，给定原始会话编号时用 build_session_scope_id。
    """
    base_id = str(base_id)
    if adapter and ("#" in base_id or base_id.startswith("~id:")):
        base_id = "~id:" + quote(base_id, safe="")
    prefix = f"{adapter}:" if adapter else ""
    return f"{prefix}{base_id}{session_suffix}"


def build_session_scope_id(adapter: str, base_id: str, session_id: str) -> str:
    """自然会话使用频道原生标识，只有不同的子会话才追加后缀。"""
    suffix = f"#{session_id}" if session_id and session_id != base_id else ""
    return build_scope_id(adapter, base_id, suffix)


def build_entity_scope(scope_type: str, adapter: str, base_id: str, session_id: str = "") -> str:
    """统一构造 entity_scope：``user_qq:123`` / ``group_qq:456`` / ``user_webui:u#chat``。

    全仓禁止手工 f-string 拼 scope，一律经此函数，保证格式单点定义。
    session_id 为空或与 base_id 相同（自然会话）时不拼后缀。
    """
    return f"{scope_type}_{build_session_scope_id(adapter, base_id, session_id)}"


def parse_scope_id(raw_id: str) -> tuple[str, str, str]:
    """先分离子会话，避免将会话编号中的冒号误判为频道前缀。"""
    identity, _, session = raw_id.partition("#")
    adapter, sep, base = identity.partition(":")
    if not sep:
        return "", identity, session
    if base.startswith("~id:"):
        base = unquote(base[4:])
    elif not base and session:
        # 以前未转义的原生频道名以井号起始。
        name, _, session = session.partition("#")
        base = "#" + name if name else ""
    return adapter, base, session


def parse_entity_scope(scope: str) -> tuple[str, str, str, str]:
    """解析实体 scope，返回 (scope_type, adapter, base_id, session_id)。

    支持新格式 ``user_qq:123`` / ``group_qq:456`` / ``user_webui:u#chat_id``
    与旧格式 ``user_123`` / ``group_456``（旧格式 adapter 返回空串）；
    无法识别时返回 ("", "", "", "")。
    """
    if not scope or "_" not in scope:
        return "", "", "", ""
    scope_type, raw_id = scope.split("_", 1)
    if scope_type not in ("user", "group") or not raw_id:
        return "", "", "", ""
    adapter, base_id, session_id = parse_scope_id(raw_id)
    if not base_id:
        return "", "", "", ""
    return scope_type, adapter, base_id, session_id


def is_conversation_scope(scope: str) -> bool:
    """是否为可路由的会话 scope（user_/group_ 前缀、base id 可解析且含频道前缀）。

    待回复队列与提醒等投递面的合法性判据：可路由要求 scope 自带频道前缀
    （出站投递据此解析目标频道）。缺少前缀的旧格式（如 "user_123"）与
    "_global" 一样既无法投递也无法被回复路径正确消费，入队会让自主循环空转。
    """
    scope_type, adapter, _base_id, _session_id = parse_entity_scope(scope)
    return bool(scope_type and adapter)

