"""宿主与 SDK 复用的模型配置解析；不导入或打开 Cognee 数据库。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import MODEL_SOURCE_AUTO, CogneeChatModelConfig, CogneeConfig
from .embedding_identity import validate_embedding
from .llm_bridge import CogneeConfigError, resolve_chat_llm_config, resolve_embedding_llm_config


def resolve_models(config: CogneeConfig) -> tuple[dict[str, Any], dict[str, Any]]:
    from agent.llm import get_llm_manager

    manager = get_llm_manager()
    chat = resolve_chat_llm_config(config.chat, manager)
    embedding = resolve_embedding_llm_config(config.embedding, manager)
    if not embedding:
        raise CogneeConfigError("尚未配置 Embedding 模型，请在模型管理中添加")
    return chat, validate_embedding(Path(config.absolute_data_root), embedding)


def validate_chat(chat: CogneeChatModelConfig) -> None:
    """允许尚无模型的自动配置等待接入，明确选择的抽取目标始终校验。"""
    from agent.llm import get_llm_manager
    from agent.llm.config import ModelType

    manager = get_llm_manager()
    if chat.source != MODEL_SOURCE_AUTO or manager.get_all_by_type(ModelType.CHAT):
        resolve_chat_llm_config(chat, manager)


def validate_models(config: CogneeConfig) -> None:
    if not config.enabled:
        return
    from agent.llm import get_llm_manager

    validate_chat(config.chat)
    payload = resolve_embedding_llm_config(config.embedding, get_llm_manager())
    if payload:
        validate_embedding(Path(config.absolute_data_root), payload)
