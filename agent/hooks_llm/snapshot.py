"""完整冻结触发时的消息链，缓存分层标记只在最终发送边界剥离。

模型可见：继承正文、工具调用及结果，不继承父任务的协议私有推理。
Token 影响：省去父任务的推理载体，溢出仍由统一压缩器处理。
缓存影响：保持原消息顺序、内容与分层；钩子指令追加到尾部。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from agent.llm.reasoning_replay import detached_message


def freeze_messages(messages: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """深拷贝消息及嵌套工具、多模态内容，隔离父对话的后续写入。"""
    return deepcopy([detached_message(message) for message in messages or [] if isinstance(message, dict)])
