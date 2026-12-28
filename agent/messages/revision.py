"""平台原话的编辑、撤回及附件补齐事实。

模型沿原会话看到变更类型、原生消息 ID、独立事件 ID 和本次内容。
Token 增量为两项短标签，仅出现在实际变更事件上。
缓存沿用原文，新事实只追加，不重写历史或稳定前缀。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.tags import tag_label

RevisionAction = Literal["edit", "recall", "attachment"]


class MessageRevision(BaseModel):
    """消息 ID 始终指向平台原话。独立事件 ID 用于重投核对和版本追溯。"""

    model_config = ConfigDict(frozen=True)
    action: RevisionAction
    event_id: str = Field(min_length=1)

    def header(self) -> str:
        return tag_label("revision", self.action) + tag_label("event_id", self.event_id)
