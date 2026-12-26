"""按调用的模型类型控制失败后是否尝试下一候选。

模型看到：失败时仅已启用切换的能力会向下一候选发送同一请求。
Token：首选请求用量不变，关闭切换可避免额外模型调用。
缓存：策略在路由时读取，不注入消息或改动提示词前缀。
"""

from agent.llm.config import ModelType
from core.config import get_config_bool, register_configs_safe


def _key(kind: ModelType) -> str:
    return f"model_fallback_{kind.value}"


def fallback_enabled(kind: ModelType) -> bool:
    """读取当前类型的跨模型切换策略，对话和视觉识别默认开启。"""
    return get_config_bool(_key(kind), kind in (ModelType.CHAT, ModelType.VISION))


def fallback_settings() -> dict[str, bool]:
    """与模型管理页一致，仅提供已注册的开关。"""
    return {kind.value: fallback_enabled(kind) for kind in ModelType if kind != ModelType.REALTIME}


def set_fallback(model_type: str, enabled: bool) -> None:
    """按能力写入既有配置项，保留环境变量优先级与配置通知。"""
    from agent.config import save_config_value
    from agent.llm.changes import models_changed

    if model_type not in fallback_settings() or type(enabled) is not bool:
        raise ValueError("请指定可用的模型类型与布尔开关")
    save_config_value(_key(ModelType(model_type)), enabled)
    models_changed()


register_configs_safe({
    "models/fallback": {
        _key(kind): {
            "description": f"{kind.value} 首选模型调用失败后，按优先级尝试下一候选",
            "default": kind in (ModelType.CHAT, ModelType.VISION),
            "tag": kind.value,
        }
        for kind in ModelType if kind != ModelType.REALTIME
    },
})
