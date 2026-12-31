"""
BotConfigProvider：AnelfAgent 集中配置访问层。

LLM 客户端配置由 LLMManager 管理（config/llm_clients.json），
此模块管理运行参数、人设和 MCP 等全局设置；MindConfig 供思维、上下文与记忆层共享。
保存和重载原位更新配置对象，消费者可持有引用，不需要经 Mind 转发读取。

支持环境变量覆盖：``ANELF_<KEY>`` 格式的环境变量会覆盖对应配置。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import ConfigValueType
from core.config import parse_env_value as _parse_env_value
from core.log import log
from core.path import ConfigPaths

_ENV_PREFIX = "ANELF_"

DEFAULT_MEMORY_TIME_DECAY_DAYS = 90
DEFAULT_MEMORY_WARN_THRESHOLD = 4_000
DEFAULT_MEMORY_MAX_PER_TYPE = 5_000

_MIND_CONFIGS = {
    "mind/core": {
        "llm_stream_enabled": {
            "title": "LLM 流式输出",
            "description": "LLM 流式输出（关闭则整段返回；前缀缓存读写仅在流式下可观测）",
            "default": True,
        },
        "heartbeat_interval": {
            "description": "心跳间隔",
            "default": 300.0,
            "advanced": True,
            "min": 60,
            "unit": "秒",
        },
        "autonomous_decision_interval": {
            "title": "定时自主决策间隔",
            "description": (
                "定时自主决策间隔（默认 1 小时）：心跳维护后到期才调用决策模型；"
                "不改变维护、定时任务或空闲任务的调度，不延迟消息和后台通知处理"
            ),
            "default": 3600.0,
            "min": 60,
            "unit": "秒",
        },
        "heartbeat_busy_defer_seconds": {
            "title": "心跳忙碌延后间隔",
            "description": "主思维忙碌时延后提交心跳的秒数，也是已受理后台工作让路给新消息的宽限期",
            "default": 60.0,
            "advanced": True,
            "min": 5,
            "unit": "秒",
        },
        "auto_cycle_base_delay": {
            "title": "自主循环续轮退避",
            "description": "自主循环续轮退避基数（指数封顶 8s）；正常续轮有待回复消息时不退避，异常恢复始终退避",
            "default": 0.5,
            "advanced": True,
            "min": 0.1,
            "unit": "秒",
        },
        "conversation_analysis_threshold": {
            "description": "对话分析阈值（消息数）",
            "default": 5,
            "advanced": True,
            "unit": "条",
        },
        "max_tool_iterations": {
            "title": "最大工具调用轮次",
            "description": "最大工具调用轮次（0 = 不设上限，仅正数限制轮次）",
            "default": 0,
            "advanced": True,
            "min": 0,
            "unit": "轮",
        },
        "force_tool_use": {
            "title": "强制工具选择",
            "description": "纯工具模式：强制 LLM 工具选择（tool_choice=required）；普通回复通常无需开启",
            "default": False,
            "advanced": True,
        },
        "background_wait_timeout": {
            "description": "后台任务等待：单次挂起上限",
            "default": 30.0,
            "advanced": True,
            "unit": "秒",
        },
        "background_wait_budget": {
            "title": "后台任务等待预算",
            "description": "后台任务等待：单轮累计挂起预算，耗尽后将控制权交回 AI",
            "default": 120.0,
            "advanced": True,
            "unit": "秒",
        },
        "log_ai_output": {
            "description": "是否记录 AI 输出日志",
            "default": True,
        },
        "send_interim_text": {
            "title": "自动投递中间正文",
            "description": "自动投递中间正文：仅判断模型明确确认是当前用户需要的进度才补投；不确定或审核不可用不投递，优先使用 send_message",
            "default": False,
        },
        "send_final_text": {
            "title": "自动投递最终正文",
            "description": "自动投递最终正文：为漏用发送工具的模型保留兜底，仅判断模型明确确认应发给当前用户才补投；不确定或审核不可用不投递，关闭不影响 send_message",
            "default": True,
        },
    },
    "mind/llm": {
        "llm_timeout": {
            "title": "模型输出停滞超时",
            "description": "单次调用无输出停滞超时（秒）：持续有输出时不限时，仅静默超时判定挂死",
            "default": 120.0,
            "advanced": True,
            "unit": "秒",
        },
        "llm_max_retries": {
            "description": "调用失败最大重试次数",
            "default": 2,
            "advanced": True,
            "unit": "次",
        },
    },
    "memory/recall": {
        "memory_recall_top_k": {
            "description": "召回返回的最大条目数",
            "default": 5,
        },
        "memory_recall_min_score": {
            "description": "召回最低相关分（0~1，越高越严格）",
            "default": 0.1,
            "value_type": ConfigValueType.RANGE,
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "short_term_memory_size": {
            "description": "短期记忆容量（条）",
            "default": 10,
        },
        "vector_search_batch_size": {
            "description": "向量搜索批量大小",
            "default": 500,
            "advanced": True,
        },
        "tool_recall_top_n": {
            "description": "工具召回保留的 Top-N 数量",
            "default": 10,
            "advanced": True,
        },
        "conv_recall_scan_limit": {
            "description": "深度检索：向量扫描的最大历史消息条数",
            "default": 500,
            "advanced": True,
        },
        "conv_recall_backfill_batch": {
            "description": "深度检索：每次工具调用的向量回填批次大小",
            "default": 30,
            "advanced": True,
        },
        "conv_recall_min_score": {
            "description": "深度检索：最低相似度（0~1，低于则丢弃）",
            "default": 0.25,
            "advanced": True,
            "value_type": ConfigValueType.RANGE,
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "conv_recall_max_results": {
            "description": "深度检索：单次最大返回条数",
            "default": 10,
            "advanced": True,
            "unit": "条",
        },
        "memory_state_past_days": {
            "description": "state 类记忆（持续状态）超期天数：超期后按过去时渲染并检索降权",
            "default": 7,
            "advanced": True,
            "unit": "天",
        },
        "memory_episode_past_days": {
            "description": "episode 类记忆（一次性事件）超期天数",
            "default": 3,
            "advanced": True,
            "unit": "天",
        },
        "memory_temporal_expired_weight": {
            "description": "超期 state/episode 记忆的检索降权系数（0~1，1 为不降权）",
            "default": 0.5,
            "advanced": True,
            "value_type": ConfigValueType.RANGE,
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
    },
    "memory/cross_channel": {
        "cross_channel_enabled": {
            "description": "是否启用跨频道对话关联感知",
            "default": True,
        },
        "cross_channel_window_minutes": {
            "description": "跨会话历史召回的近期活动窗口；新消息感知按待回复状态判断",
            "default": 30,
            "advanced": True,
            "unit": "分钟",
        },
        "cross_channel_recall_min_score": {
            "description": "语义召回最低相似度（0~1）",
            "default": 0.45,
            "advanced": True,
            "value_type": ConfigValueType.RANGE,
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "cross_channel_recall_max_results": {
            "description": "语义召回最大条数",
            "default": 3,
            "advanced": True,
            "unit": "条",
        },
        "cross_channel_recall_scan_limit": {
            "description": "每会话扫描消息数",
            "default": 50,
            "advanced": True,
        },
        "cross_channel_narrative_max_chars": {
            "description": "跨会话通知每轮共享字符预算，超出时仅提示摘要并保留未读，0 关闭",
            "default": 12000,
            "advanced": True,
            "unit": "字符",
        },
        "cross_channel_narrative_max_items": {
            "description": "实时感知的其他待回复会话数上限（群聊仅 @ AI，私聊正常感知）",
            "default": 3,
            "advanced": True,
            "unit": "会话",
        },
    },
    "memory/notes": {
        "auto_consolidate_enabled": {
            "description": "心跳时是否自动整理便签",
            "default": True,
        },
        "heartbeat_max_entries": {
            "description": "心跳便签最大条目数",
            "default": 50,
            "advanced": True,
            "unit": "条",
        },
        "notes_events_retention_days": {
            "description": "events 日期便签保留天数，超期提炼归档后删除",
            "default": 30,
            "advanced": True,
            "unit": "天",
        },
        "notes_events_distill_enabled": {
            "description": "过期日期便签删除前是否先提炼进长期记忆",
            "default": True,
            "advanced": True,
        },
    },
    "memory/limits": {
        "memory_time_decay_days": {
            "title": "记忆时间衰减天数",
            "description": "检索和遗忘评分中时间权重的半衰期，天数越大，旧记忆的权重下降越慢",
            "default": DEFAULT_MEMORY_TIME_DECAY_DAYS,
            "advanced": True,
            "unit": "天",
        },
        "memory_warn_threshold": {
            "description": "记忆数量警告阈值",
            "default": DEFAULT_MEMORY_WARN_THRESHOLD,
            "advanced": True,
            "unit": "条",
        },
        "memory_max_per_type": {
            "title": "每类记忆最大数量",
            "description": "单类活跃记忆超出上限时，自动整理优先归档低分条目。永久记忆不受限",
            "default": DEFAULT_MEMORY_MAX_PER_TYPE,
            "advanced": True,
            "unit": "条",
        },
    },
}

# 网络与工作区配置（原 Settings 页直改 app_config，收编进统一配置注册表）
_NETWORK_CONFIGS = {
    "system/workspace": {
        "workspace_root": {
            "description": "工作区根目录（相对路径基于进程启动目录解析）",
            "default": "workspace",
        },
        "sandbox_enabled": {
            "description": "文件系统沙箱：限制文件工具只能访问工作区内路径",
            "default": True,
        },
        "sandbox_shell_write_check": {
            "description": "沙箱写检查：shell 命令涉及工作区外写入时拦截",
            "default": True,
            "advanced": True,
        },
    },
}

_ENV_MAPPING: Dict[str, str] = {
    "ANELF_LLM_STREAM_ENABLED": "llm_stream_enabled",
    "ANELF_PERSONAS_DIR": "personas_dir",
    "ANELF_PERSONAS_CONFIG_PATH": "personas_config_path",
    "ANELF_MCP_CONFIG_PATH": "mcp_config_path",
    "ANELF_SQLITE_PATH": "sqlite_path",
    "ANELF_MAX_CONVERSATION_SIZE": "max_conversation_size",
    "ANELF_MAX_TOOL_ITERATIONS": "max_tool_iterations",
}


@dataclass
class LLMConfig:
    """LLM 运行时参数（仅保留与客户端无关的全局开关）。"""
    stream_enabled: bool = True


@dataclass
class MindConfig:
    """Mind 可调参数（持久化到 config/mind_config.json）。

    反思相关配置已迁移到 config/introspection.json，
    由 IntrospectionConfig 管理。
    """
    heartbeat_interval: float = 300.0
    autonomous_decision_interval: float = 3600.0
    # 心跳忙碌延后轮询间隔：AI 执行中时按此间隔轮询，空闲后立即补跑
    heartbeat_busy_defer_seconds: float = 60.0
    conversation_analysis_threshold: int = 5
    max_tool_iterations: int = 0
    # 纯工具模式：思维循环中 LLM 调用强制工具选择（tool_choice=required）。
    # 默认关闭，允许独立最终正文交给统一投递管道。
    force_tool_use: bool = False
    # 后台任务等待：等待意图挂起的单次上限 / 单轮回复累计预算（秒）
    background_wait_timeout: float = 30.0
    background_wait_budget: float = 120.0
    log_ai_output: bool = True
    send_interim_text: bool = False
    send_final_text: bool = True
    # 记忆搜索配置
    vector_search_batch_size: int = 500
    memory_recall_top_k: int = 5
    memory_recall_min_score: float = 0.1
    memory_time_decay_days: int = DEFAULT_MEMORY_TIME_DECAY_DAYS
    # temporal_scope 时间语义（state/episode 超期降权与过去时渲染）
    memory_state_past_days: int = 7
    memory_episode_past_days: int = 3
    memory_temporal_expired_weight: float = 0.5
    # 记忆管理配置
    memory_warn_threshold: int = DEFAULT_MEMORY_WARN_THRESHOLD
    memory_max_per_type: int = DEFAULT_MEMORY_MAX_PER_TYPE
    # 便签整理配置
    heartbeat_max_entries: int = 50
    auto_consolidate_enabled: bool = True
    # events 日期便签生命周期
    notes_events_retention_days: int = 30
    notes_events_distill_enabled: bool = True
    # 短期记忆 & 工具召回
    short_term_memory_size: int = 10
    tool_recall_top_n: int = 10
    # LLM 调用参数
    llm_timeout: float = 120.0
    llm_max_retries: int = 2
    # 深度对话历史检索配置
    conv_recall_scan_limit: int = 500
    conv_recall_backfill_batch: int = 30
    conv_recall_min_score: float = 0.25
    conv_recall_max_results: int = 10
    # 跨频道感知配置
    cross_channel_enabled: bool = True
    cross_channel_window_minutes: int = 30
    cross_channel_recall_min_score: float = 0.45
    cross_channel_recall_max_results: int = 3
    cross_channel_recall_scan_limit: int = 50
    cross_channel_narrative_max_items: int = 3
    cross_channel_narrative_max_chars: int = 12000
    # 工具系统提示规则（每条一行，注入到 LLM system prompt）；实际内容由 mind_config.json 提供
    tool_system_rules: List[str] = field(default_factory=list)


@dataclass
class BotConfig:
    """AnelfAgent 全局配置聚合。"""
    llm: LLMConfig = field(default_factory=LLMConfig)
    mind: MindConfig = field(default_factory=MindConfig)
    personas_dir: str = ConfigPaths.PERSONAS_DIR
    personas_config_path: str = ConfigPaths.PERSONAS_INDEX
    mcp_config_path: str = ConfigPaths.MCP_SERVERS
    sqlite_path: str = ConfigPaths.SQLITE_DB
    max_conversation_size: int = 30


# MindConfig 全部字段名（定义顺序）：持久化、配置面同步与 Web 读写面的统一字段清单
MIND_CONFIG_FIELDS: tuple[str, ...] = tuple(f.name for f in dataclass_fields(MindConfig))


class BotConfigProvider:
    """
    集中配置提供器。

    加载优先级（后者覆盖前者）：
    1. BotConfig 默认值
    2. ConfigManager 持久化值
    3. 环境变量覆盖（``ANELF_`` 前缀）
    """

    def __init__(self) -> None:
        self._config = BotConfig()
        self._cm_available = False
        self._register_configs()
        self._load_from_cm()
        self._load_mind_config()
        self._apply_env_overrides()

    @staticmethod
    def _register_configs() -> None:
        try:
            from core.config import register_configs
            register_configs(_MIND_CONFIGS)
            register_configs(_NETWORK_CONFIGS)
        except Exception:
            log("配置注册跳过（ConfigManager 不可用）", "DEBUG")

    def _load_from_cm(self) -> None:
        try:
            from core.config import ConfigManager
            self._cm_available = True
        except ImportError:
            log("core.config 不可用，使用默认配置", "DEBUG")
            return

        self._config.llm.stream_enabled = bool(
            ConfigManager.get("llm_stream_enabled", self._config.llm.stream_enabled)
        )

        for attr in ("personas_dir", "personas_config_path", "mcp_config_path", "sqlite_path", "max_conversation_size"):
            val = ConfigManager.get(attr)
            if val is not None:
                current = getattr(self._config, attr)
                setattr(self._config, attr, type(current)(val))

        mc = self._config.mind
        for attr in MIND_CONFIG_FIELDS:
            val = ConfigManager.get(attr)
            if val is not None:
                current = getattr(mc, attr)
                try:
                    setattr(mc, attr, type(current)(val))
                except (TypeError, ValueError):
                    log("_load_from_cm 异常已忽略", "DEBUG")

    @property
    def mind_config_path(self) -> str:
        if self._cm_available:
            from core.config import ConfigManager
            return str(ConfigManager.get("mind_config_path", ConfigPaths.MIND_CONFIG))
        return ConfigPaths.MIND_CONFIG

    def _apply_env_overrides(self) -> None:
        """从环境变量覆盖配置。"""
        overridden: list[str] = []

        for env_key, config_attr in _ENV_MAPPING.items():
            env_val = os.environ.get(env_key)
            if env_val is None:
                continue

            parsed = _parse_env_value(env_val)

            if config_attr == "llm_stream_enabled":
                self._config.llm.stream_enabled = bool(parsed)
            elif hasattr(self._config, config_attr):
                setattr(self._config, config_attr, parsed)

            overridden.append(f"{env_key}={parsed}")

        if overridden:
            log(f"环境变量覆盖配置: {', '.join(overridden)}")

    def _load_mind_config(self) -> None:
        p = Path(self.mind_config_path)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text("utf-8"))
            mc = self._config.mind
            for k in MIND_CONFIG_FIELDS:
                if k in data:
                    val = data[k]
                    current = getattr(mc, k)
                    if isinstance(current, (list, dict)):
                        setattr(mc, k, val)
                    else:
                        setattr(mc, k, type(current)(val))

            self._sync_mind_to_config_manager()
        except Exception as exc:
            log(f"Mind 配置加载失败: {exc}", "WARNING")

    def _sync_mind_to_config_manager(self) -> None:
        """将 MindConfig 值同步到 ConfigManager，供 ConfigRegistry 查询。"""
        if not self._cm_available:
            return
        try:
            from core.config import ConfigManager
            mc = self._config.mind
            for k in MIND_CONFIG_FIELDS:
                ConfigManager.set(k, getattr(mc, k))
                setattr(mc, k, ConfigManager.get(k))
        except Exception as e:
            log(f"Mind 配置同步到 ConfigManager 失败: {e}", "DEBUG")

    def save_mind_config(self, **overrides: Any) -> None:
        """保存 Mind 配置（未知字段拒绝）。"""
        self._commit_mind_config(overrides)

    def commit_heartbeat_interval(self, seconds: float, revision: str, publish_schedule: Callable[[], None]) -> None:
        """在同一原子替换中提交心跳间隔和配套调度修订。"""
        self._commit_mind_config({"heartbeat_interval": seconds}, heartbeat_revision=revision, publish=publish_schedule)

    def has_heartbeat_revision(self, revision: str) -> bool:
        """读取两份配置共同的持久提交点，用于恢复未整理的调度文件。"""
        path = Path(self.mind_config_path)
        try:
            stored = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return False
        return stored.get("_heartbeat_revision") == revision

    def _commit_mind_config(
        self, overrides: dict[str, Any], *, heartbeat_revision: str | None = None, publish: Callable[[], None] | None = None,
    ) -> None:
        from core.file_utils import file_write_lock

        path = Path(self.mind_config_path)
        with file_write_lock(path):
            self._write_mind_config(path, overrides, heartbeat_revision)
            if publish is not None:
                publish()
            self._sync_mind_to_config_manager()
            log(f"Mind 配置已保存: {path}")

    def _write_mind_config(self, path: Path, overrides: dict[str, Any], heartbeat_revision: str | None) -> None:
        unknown = sorted(set(overrides) - set(MIND_CONFIG_FIELDS))
        if unknown:
            raise ValueError(
                f"未知 Mind 配置字段: {', '.join(unknown)}（合法字段见 MindConfig）"
            )
        from core.config import ConfigManager
        locked = [key for key in overrides if ConfigManager.environment_override(key)]
        if locked:
            raise ValueError(f"配置由环境变量管理: {', '.join(locked)}")
        mc = replace(self._config.mind)
        for k, v in overrides.items():
            current = getattr(mc, k)
            if isinstance(current, (list, dict)):
                setattr(mc, k, v)
            elif isinstance(current, str):
                setattr(mc, k, str(v))
            else:
                setattr(mc, k, type(current)(v))
        data = {key: getattr(mc, key) for key in MIND_CONFIG_FIELDS}
        previous = json.loads(path.read_text("utf-8")) if path.exists() else {}
        for key in data:
            if ConfigManager.environment_override(key):
                data[key] = previous.get(key, getattr(MindConfig(), key))
        from core.file_utils import atomic_write_text
        document = dict(data)
        revision = heartbeat_revision or previous.get("_heartbeat_revision")
        if revision:
            document["_heartbeat_revision"] = revision
        atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2))
        # 保留消费者持有的 MindConfig 引用，仅在持久化后发布新值。
        for key, value in data.items():
            setattr(self._config.mind, key, value)

    def reload(self) -> None:
        self._load_from_cm()
        self._load_mind_config()
        self._apply_env_overrides()

    @property
    def llm(self) -> LLMConfig:
        return self._config.llm

    @property
    def mind(self) -> MindConfig:
        return self._config.mind

    @property
    def config(self) -> BotConfig:
        return self._config

    # ------------------------------------------------------------------
    # LLM 客户端配置（委托给 LLMManager）
    # ------------------------------------------------------------------

    def save_llm_config(self, **kwargs: Any) -> None:
        """保存 LLM 配置。

        stream_enabled 保存到 ConfigManager，
        其余客户端参数（model, base_url, api_key 等）同步到 LLMManager 默认客户端。
        """
        if "stream_enabled" in kwargs:
            self._config.llm.stream_enabled = bool(kwargs.pop("stream_enabled"))
            if self._cm_available:
                from core.config import ConfigManager
                ConfigManager.set("llm_stream_enabled", self._config.llm.stream_enabled)
                ConfigManager.save()

        kwargs.pop("mode", None)
        kwargs.pop("ollama_host", None)

        if kwargs:
            self._update_llm_client(**kwargs)

        from core.event_bus import EVENT_CONFIG_CHANGED, event_bus
        try:
            import asyncio
            loop = asyncio.get_running_loop()
            loop.create_task(event_bus.emit(EVENT_CONFIG_CHANGED, {"keys": list(kwargs.keys())}))
        except RuntimeError:
            log("无事件循环，config_changed 事件延迟发射", "DEBUG")

    @staticmethod
    def _update_llm_client(**kwargs: Any) -> None:
        """将客户端参数同步到 LLMManager 默认客户端。"""
        try:
            from agent.llm import get_llm_manager
            manager = get_llm_manager()
            default_name = manager.default_name
            if not default_name:
                log("无默认 LLM 客户端，跳过配置同步", "DEBUG")
                return
            manager.update_model(default_name, **kwargs)
        except Exception as exc:
            log(f"同步 LLM 客户端配置失败: {exc}", "WARNING")

    # ------------------------------------------------------------------
    # 人设管理
    # ------------------------------------------------------------------

    def _personas_dir(self) -> Path:
        return Path(self._config.personas_dir)

    def _personas_index_path(self) -> Path:
        return Path(self._config.personas_config_path)

    def list_personas(self) -> List[Dict[str, Any]]:
        """列出所有可用人设（名称、描述、是否活跃）。"""
        active = self.get_active_persona_name()
        d = self._personas_dir()
        result: List[Dict[str, Any]] = []
        if not d.is_dir():
            return result
        for f in sorted(d.iterdir()):
            if f.suffix != ".json" or f.name == "index.json":
                continue
            try:
                data = json.loads(f.read_text("utf-8"))
                key = f.stem
                result.append({
                    "key": key,
                    "name": data.get("name", key),
                    "description": data.get("description", ""),
                    "active": key == active,
                })
            except Exception:
                log(f"读取人设失败: {f}", "WARNING")
        return result

    def get_active_persona_name(self) -> str:
        """获取当前活跃人设的 key（文件名去掉 .json）。"""
        p = self._personas_index_path()
        if p.exists():
            try:
                data = json.loads(p.read_text("utf-8"))
                return str(data.get("active", ""))
            except Exception:
                log(f"读取人设索引失败: {p}", "WARNING")
        return ""

    def set_active_persona(self, key: str) -> bool:
        """设置活跃人设。"""
        persona_file = self._personas_dir() / f"{key}.json"
        if not persona_file.exists():
            log(f"人设文件不存在: {persona_file}", "ERROR")
            return False
        p = self._personas_index_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"active": key}, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"活跃人设已切换: {key}")
        return True

    def get_persona_config(self, key: Optional[str] = None) -> Dict[str, Any]:
        """获取指定人设配置（默认获取活跃人设）。"""
        key = key or self.get_active_persona_name()
        if not key:
            return {"name": "", "description": "", "personality": []}
        p = self._personas_dir() / f"{key}.json"
        if p.exists():
            try:
                return json.loads(p.read_text("utf-8"))
            except Exception:
                log(f"读取人设配置失败: {p}", "ERROR")
        return {"name": key, "description": "", "personality": []}

    def save_persona_config(self, key: str, data: Dict[str, Any]) -> None:
        """保存人设配置。"""
        d = self._personas_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{key}.json"
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"人设配置已保存: {key}")

    def delete_persona(self, key: str) -> bool:
        """删除人设。"""
        if key == self.get_active_persona_name():
            log("不能删除当前活跃人设", "WARNING")
            return False
        p = self._personas_dir() / f"{key}.json"
        if p.exists():
            p.unlink()
            log(f"人设已删除: {key}")
            return True
        return False

    # ------------------------------------------------------------------
    # MCP 配置
    # ------------------------------------------------------------------

    def get_mcp_config(self) -> Dict[str, Any]:
        p = Path(self._config.mcp_config_path)
        if p.exists():
            try:
                return json.loads(p.read_text("utf-8"))
            except Exception:
                log(f"读取 MCP 配置失败: {p}", "ERROR")
        return {"servers": []}

    def save_mcp_config(self, data: Dict[str, Any]) -> None:
        p = Path(self._config.mcp_config_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# 全局单例
_provider: Optional[BotConfigProvider] = None


def get_config_provider() -> BotConfigProvider:
    global _provider
    if _provider is None:
        _provider = BotConfigProvider()
    return _provider


def get_mind_config() -> MindConfig:
    """获取 Mind 配置（安全兜底，永不抛异常）。"""
    try:
        return get_config_provider().mind
    except Exception:
        return MindConfig()


def save_config_value(key: str, value: Any) -> None:
    """统一配置写入：MindConfig 字段路由 save_mind_config（双轨同步 + 实时生效），
    其余走 ConfigManager.set_persisted（落盘成功后通知消费方热更）。

    Web 的 PUT /config/meta 与本函数是同一写纪律的两个入口，AI 配置工具应走这里。
    """
    from core.config import ConfigManager

    environment = ConfigManager.environment_override(key)
    if environment is not None:
        raise ValueError(f"配置由环境变量 {environment} 管理，请修改环境变量")
    if key in MIND_CONFIG_FIELDS:
        get_config_provider().save_mind_config(**{key: value})
    else:
        ConfigManager.set_persisted({key: value})
