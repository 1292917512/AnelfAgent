"""
LLMManager — 多 LLM 客户端管理器（供应商-模型层级）。

从 config/llm_clients.json 加载/保存配置，
供应商共享 base_url / api_key，模型独立参数。
按类型的优先级列表决定模型选择顺序。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from copy import deepcopy
from dataclasses import replace
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Concatenate, Dict, List, NamedTuple, Optional, ParamSpec, TypeVar

import litellm

from agent.delegation.profile import (
    BUILTIN_AGENT_NAMES,
    DIFFICULTY_AGENTS,
    DIFFICULTY_DESCRIPTIONS,
    MAX_BLOCKED_TOOLS,
    MAX_TOOL_TAGS,
    AgentFacets,
    SubAgentProfile,
    normalize_instructions,
    normalize_tag_list,
    parse_output_schema,
    valid_sub_agent_name,
)
from agent.llm.config import ProviderConfig
from agent.llm.fallback import fallback_enabled
from agent.llm.llm_client import (
    API_TYPE_ANTHROPIC,
    LLMClient,
    LLMClientConfig,
    LLMNotConfiguredError,
    ModelType,
)
from agent.llm.reasoning import REASONING_FIELDS, endpoint_key, standard_thinking
from agent.llm.reasoning_probe import detect_efforts
from agent.llm.reply_reasoning import effort_choices, validate_reply_defaults
from agent.llm.request_observation import RequestObservation, observation_kwargs
from agent.llm.types import ChatResult
from core.entity import BaseEntity, EntityType
from core.file_utils import atomic_write_text
from core.log import error, info, log, warning
from core.network import ProxyMode
from core.path import ConfigPaths

if TYPE_CHECKING:
    from agent.llm.media_client import MediaClient

_CONFIG_PATH = ConfigPaths.LLM_CLIENTS
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _config_write(method: Callable[Concatenate[LLMManager, _P], _R]) -> Callable[Concatenate[LLMManager, _P], _R]:
    """串行化同一管理器的配置读改写，与磁盘热重载共用临界区。"""
    @wraps(method)
    def locked(manager: LLMManager, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with manager._config_lock:
            return method(manager, *args, **kwargs)

    return locked


class _ParsedConfig(NamedTuple):
    """llm_clients.json 的结构化解析结果（启动全量应用与热重载 reconcile 共用）。"""

    providers: Dict[str, ProviderConfig]
    provider_order: List[str]
    model_configs: Dict[str, LLMClientConfig]
    type_priorities: Dict[str, List[str]]
    default_chat: str
    sub_agents: Dict[str, SubAgentProfile]


class LLMManager(BaseEntity):
    """管理多个供应商和 LLMClient 实例。

    按 type_priorities 中的顺序选择模型，同类型下排在前面的优先使用。
    """

    _entity_type = EntityType.SERVICE
    _entity_description = "LLM 管理器 — 管理多个大语言模型客户端实例"

    def __init__(self, config_path: str = _CONFIG_PATH) -> None:
        self._config_path = Path(config_path)
        self._providers: Dict[str, ProviderConfig] = {}
        self._provider_order: List[str] = []
        self._clients: Dict[str, LLMClient] = {}
        self._type_priorities: Dict[str, List[str]] = {}
        self._default_chat: str = ""
        # 配置加载失败的原始错误（get_default 报错时附带，避免根因被掩埋）
        self._load_error: str = ""
        # 无可用模型时的共享占位客户端（避免每次 get_default 重建实体）
        self._empty_client: Optional[LLMClient] = None
        # 子代理统一注册表：内置难度档 + 自定义档案（_apply_config 填充；
        # 空配置首存时 save_config 也依赖此初始值）
        self._sub_agents: Dict[str, SubAgentProfile] = {}
        # Web、同步实体工具与配置观察器共享同一个配置提交边界。
        self._config_lock = threading.RLock()
        self._probing_models: set[str] = set()
        self._load_config()
        super().__init__()

    @property
    def config_path(self) -> str:
        """配置文件路径（ConfigWatcher 注册监听用）。"""
        return str(self._config_path)

    # ------------------------------------------------------------------
    # 配置持久化
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        if not self._config_path.exists():
            info("LLM 客户端配置不存在，创建空配置", tag="模型")
            # 空配置也要经 _apply_config：合成内置难度档等注册表初始结构
            self._apply_config({})
            self.save_config()
            return
        try:
            from core.config import expand_env_refs
            data = expand_env_refs(json.loads(self._config_path.read_text(encoding="utf-8")))
            self._apply_config(data)
            info(
                f"已加载 {len(self._clients)} 个模型 / {len(self._providers)} 个供应商 "
                f"(默认: {self._default_chat})",
                tag="模型",
            )
        except Exception as exc:
            self._load_error = str(exc)
            # 备份损坏文件，避免后续 save_config 覆盖掉可人工恢复的原始内容
            try:
                backup = self._config_path.with_suffix(
                    self._config_path.suffix + f".corrupt-{int(time.time())}"
                )
                self._config_path.replace(backup)
                error(
                    f"加载 LLM 配置失败: {exc}（原文件已备份到 {backup.name}，"
                    f"修复后可手动还原）",
                    tag="模型",
                )
            except OSError:
                error(f"加载 LLM 配置失败: {exc}（损坏文件备份失败）", tag="模型")
            # 损坏文件按空配置运行（不写盘）：合成内置难度档等注册表初始结构，
            # 否则本次运行期难度档解析静默回退默认模型、内置档失去重名保护
            self._apply_config({})

    @staticmethod
    def _close_stale_clients(clients: List[LLMClient]) -> None:
        """同步上下文中尽力关闭旧客户端持有的代理连接池。

        _apply_config 是同步方法，无法 await；此处尝试获取运行中的事件循环
        以 fire-and-forget 方式调度异步关闭，无事件循环时静默跳过
        （进程退出或配置首次加载时旧客户端通常为空）。
        """
        if not clients:
            return
        try:
            loop = asyncio.get_running_loop()
            for client in clients:
                loop.create_task(client.close())
        except RuntimeError:
            log("_close_stale_clients 异常已忽略", "DEBUG")

    @staticmethod
    def _parse_config_data(data: Dict[str, Any]) -> _ParsedConfig:
        """把 llm_clients.json 的原始 JSON 解析为结构化配置（纯解析，不触碰运行状态）。

        启动全量应用与热重载 reconcile 共用同一解析入口，保证两条路径语义一致。
        单个无效供应商跳过并告警；类型优先级过滤到存在的模型并补全遗漏成员；
        子代理注册表播种内置难度档、迁移 legacy delegation_tiers。
        """
        providers: Dict[str, ProviderConfig] = {}
        provider_order: List[str] = []
        model_configs: Dict[str, LLMClientConfig] = {}
        for pdata in data.get("providers", []):
            try:
                prov = ProviderConfig.from_dict(pdata)
                providers[prov.id] = prov
                provider_order.append(prov.id)
                for mdata in pdata.get("models", []):
                    mid = mdata.get("id", mdata.get("name", ""))
                    if not mid:
                        continue
                    model_configs[mid] = LLMClientConfig.from_provider(prov, mid, mdata)
            except Exception as exc:
                warning(f"跳过无效供应商配置 {pdata.get('id', '?')}: {exc}", tag="模型")

        type_priorities: Dict[str, List[str]] = {
            k: [mid for mid in dict.fromkeys(v) if mid in model_configs and k in model_configs[mid].routing_types]
            for k, v in data.get("type_priorities", {}).items()
        }
        # 子代理统一注册表：内置难度档（easy/medium/hard）始终在前且必然存在；
        # 自定义档案按文件顺序追加。加载容忍引用缺失模型（保留条目防数据丢失，
        # 缺失/停用由 resolve 池走查回退，list 输出标记）
        sub_agents: Dict[str, SubAgentProfile] = {
            name: SubAgentProfile(
                name=name, tier=tier,
                description=DIFFICULTY_DESCRIPTIONS[tier],
            )
            for tier, name in sorted(DIFFICULTY_AGENTS.items())
        }
        seen_builtin: set[str] = set()
        for raw_name, item in (data.get("sub_agents") or {}).items():
            if not isinstance(item, dict):
                continue
            name = str(raw_name)
            if name in BUILTIN_AGENT_NAMES:
                # 内置难度档：models 列表，描述缺省保留默认
                profile = sub_agents[name]
                profile.models = LLMManager._clean_pool(item.get("models"))
                if item.get("description"):
                    profile.description = str(item["description"])
                seen_builtin.add(name)
                continue
            if not valid_sub_agent_name(name):
                warning(f"子代理档案名称非法，已跳过: {name!r}", tag="模型")
                continue
            models = LLMManager._clean_pool(item.get("models"))
            if not models:
                # 兼容旧版单模型字段 model_id
                legacy_single = str(item.get("model_id", "") or "")
                models = [legacy_single] if legacy_single else []
            if not models:
                continue
            sub_agents[name] = SubAgentProfile(
                name=name, models=models,
                description=str(item.get("description", "") or ""),
                facets=AgentFacets.from_dict(item),
            )
        # legacy delegation_tiers 迁移：仅填充未以新格式出现的内置难度档
        # （首次加载后 save_config 写统一格式，legacy 键自然消失）
        for key, mids in (data.get("delegation_tiers") or {}).items():
            try:
                tier = int(key)
            except (TypeError, ValueError):
                continue
            builtin_name = DIFFICULTY_AGENTS.get(tier)
            if builtin_name is None or builtin_name in seen_builtin or not isinstance(mids, list):
                continue
            sub_agents[builtin_name].models = [
                mid for mid in mids
                if isinstance(mid, str) and mid in model_configs
            ]
        # 优先级补全：所有模型出现在对应类型的列表中；
        # supports_vision 的 chat 模型额外进入独立的 vision 列表（供视觉任务使用）
        for mid, cfg in model_configs.items():
            for mt in cfg.routing_types:
                plist = type_priorities.setdefault(mt, [])
                if mid not in plist:
                    plist.append(mid)
        return _ParsedConfig(
            providers=providers,
            provider_order=provider_order,
            model_configs=model_configs,
            type_priorities=type_priorities,
            default_chat=data.get("default_chat", ""),
            sub_agents=sub_agents,
        )

    def _apply_config(self, data: Dict[str, Any]) -> None:
        parsed = self._parse_config_data(data)
        # 重建客户端前关闭旧客户端持有的代理连接池，避免连接泄漏
        self._close_stale_clients(list(self._clients.values()))
        self._providers = parsed.providers
        self._provider_order = parsed.provider_order
        self._clients = {
            mid: LLMClient(config=cfg) for mid, cfg in parsed.model_configs.items()
        }
        self._type_priorities = parsed.type_priorities
        self._default_chat = parsed.default_chat
        self._sub_agents = parsed.sub_agents
        self._register_unknown_models()

    def _register_unknown_models(self) -> None:
        """将 litellm 未收录的自定义模型注册到模型信息表，使 get_model_info 可查。

        通过公开 API register_model 注册（而非直接改写 model_cost 字典），
        由 litellm 负责失效其内部的小写索引与 get_model_info LRU 缓存。
        """
        custom_models: Dict[str, Dict[str, Any]] = {}
        for client in self._clients.values():
            cfg = client.config
            model_key = cfg.litellm_model
            # register_model 会以去前缀名入库，两种形式都已存在则跳过，
            # 避免重复注册或将零值合并进内置同名条目
            if model_key in litellm.model_cost or model_key.split("/", 1)[-1] in litellm.model_cost:
                continue
            entry: Dict[str, Any] = {
                "input_cost_per_token": 0,
                "output_cost_per_token": 0,
                "cache_creation_input_token_cost": 0,
                "cache_read_input_token_cost": 0,
                "litellm_provider": model_key.split("/", 1)[0],
                "mode": cfg.model_types[0] if cfg.model_types else "chat",
                "supports_function_calling": cfg.supports_tools,
                "supports_vision": cfg.supports_vision,
            }
            # 上下文窗口是模型属性，输出预算仅在显式配置时声明
            if cfg.context_window:
                entry["max_tokens"] = cfg.context_window
                entry["max_input_tokens"] = cfg.context_window
            if cfg.max_tokens:
                entry.setdefault("max_tokens", cfg.max_tokens)
                entry["max_output_tokens"] = cfg.max_tokens
            custom_models[model_key] = entry
        if not custom_models:
            return
        litellm.register_model(custom_models)
        info(f"已注册 {len(custom_models)} 个自定义模型到 litellm 模型信息表", tag="模型")

    @_config_write
    def save_config(self, *, sub_agents: Optional[Dict[str, SubAgentProfile]] = None) -> bool:
        try:
            self._write_config(self._config_document(self._sub_agents if sub_agents is None else sub_agents))
            return True
        except Exception as exc:
            error(f"保存 LLM 配置失败: {exc}", tag="模型")
            return False

    def _config_document(
        self, profiles: dict[str, SubAgentProfile], *, updated_model: LLMClientConfig | None = None,
    ) -> dict[str, Any]:
        models: dict[str, list[dict[str, Any]]] = {}
        for mid, client in self._clients.items():
            cfg = updated_model if updated_model and mid == updated_model.name else client.config
            models.setdefault(cfg.provider_id, []).append(cfg.to_model_dict())
        providers = []
        for pid in self._provider_order:
            provider = self._providers.get(pid)
            if provider is not None:
                providers.append({**provider.to_dict(include_model_order=True), "models": models.get(pid, [])})
        return self._restore_env_refs({
            "providers": providers, "type_priorities": self._type_priorities, "default_chat": self._default_chat,
            "sub_agents": {name: profile.to_dict() for name, profile in profiles.items()},
        })

    def _write_config(self, document: dict[str, Any]) -> None:
        atomic_write_text(self._config_path, json.dumps(document, ensure_ascii=False, indent=2))
        info("LLM 配置已保存", tag="模型")

    def _restore_env_refs(self, out: Dict[str, Any]) -> Dict[str, Any]:
        """回写配置时恢复磁盘上的 ${ENV_VAR} 引用。

        密钥、请求头与嵌套参数在内存中已展开。仍与引用匹配的值保留磁盘写法。
        """
        from core.config import expand_env_refs

        try:
            disk = json.loads(self._config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return out
        except (ValueError, OSError) as exc:
            raise OSError("无法读取现有模型配置中的环境变量引用") from exc
        if not isinstance(disk, dict):
            raise OSError("现有模型配置格式无效")

        def restore(value: Any, stored: Any) -> Any:
            if isinstance(stored, str) and "${" in stored and value == expand_env_refs(stored):
                return stored
            if isinstance(value, dict) and isinstance(stored, dict):
                return {key: restore(item, stored.get(key)) for key, item in value.items()}
            if isinstance(value, list) and isinstance(stored, list):
                return [restore(item, stored[i]) if i < len(stored) else item for i, item in enumerate(value)]
            return value

        disk_providers = {
            p.get("id"): p for p in disk.get("providers", []) if isinstance(p, dict)
        }
        for prov in out.get("providers", []):
            dp = disk_providers.get(prov.get("id"))
            if not dp:
                continue
            for field in ("api_key", "base_url"):
                prov[field] = restore(prov[field], dp.get(field))
            disk_models = {
                m.get("id", m.get("name")): m for m in dp.get("models", []) if isinstance(m, dict)
            }
            for model in prov.get("models", []):
                dm = disk_models.get(model.get("id"))
                if dm:
                    for field in model.keys() - {"id", "name"}:
                        model[field] = restore(model[field], dm.get(field))
        return out

    # ------------------------------------------------------------------
    # 热重载（手改配置文件 → reconcile 精准应用，见 reload_from_disk）
    # ------------------------------------------------------------------

    def reload_from_disk(self) -> Dict[str, Any]:
        """从磁盘重载配置并 reconcile 应用变更（热更新手改的 llm_clients.json）。

        逐条 diff 精准应用：配置不变的模型客户端对象零触碰（保留运行时学习状态与
        连接池）；变化的经 update_config 原地变异（对象身份不变，持有引用不失效）；
        新增构造、删除弹出并修正默认模型。文件是真相源，本方法不写盘。
        解析失败保留当前运行配置（不改名备份——用户可能正在编辑中）。
        """
        with self._config_lock:
            return self._reload_from_disk_locked()

    def _reload_from_disk_locked(self) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "ok": False,
            "providers": {"added": [], "removed": [], "changed": []},
            "models": {"added": [], "removed": [], "changed": []},
            "default_chat": self._default_chat,
            "switched": False,
        }
        if not self._config_path.exists():
            summary["error"] = f"配置文件不存在: {self._config_path}"
            return summary
        try:
            from core.config import expand_env_refs
            data = expand_env_refs(json.loads(self._config_path.read_text(encoding="utf-8")))
            parsed = self._parse_config_data(data)
        except Exception as exc:
            summary["error"] = f"配置解析失败: {exc}"
            error(f"热重载 LLM 配置失败（保留当前运行配置）: {exc}", tag="模型")
            return summary

        # 供应商 reconcile：注册表增删改；连接字段变化经模型 reconcile 的
        # 有效配置 diff 自然传播（解析结果已合并供应商级字段），无需单独处理
        for pid in list(self._providers):
            if pid in parsed.providers:
                continue
            for mid in [m for m, c in self._clients.items() if c.config.provider_id == pid]:
                self._remove_model_internal(mid)
                summary["models"]["removed"].append(mid)
            del self._providers[pid]
            if pid in self._provider_order:
                self._provider_order.remove(pid)
            summary["providers"]["removed"].append(pid)
        for pid in parsed.provider_order:
            desired_prov = parsed.providers[pid]
            existing_prov = self._providers.get(pid)
            if existing_prov is None:
                self._providers[pid] = desired_prov
                self._provider_order.append(pid)
                summary["providers"]["added"].append(pid)
            elif existing_prov != desired_prov:
                self._providers[pid] = desired_prov
                summary["providers"]["changed"].append(pid)

        # 模型 reconcile：删除 → 新增 → 变化原地更新（顺序无关，三路独立）
        for mid in list(self._clients):
            if mid not in parsed.model_configs:
                self._remove_model_internal(mid)
                summary["models"]["removed"].append(mid)
        for mid, desired in parsed.model_configs.items():
            existing = self._clients.get(mid)
            if existing is None:
                self._clients[mid] = LLMClient(config=desired)
                summary["models"]["added"].append(mid)
                continue
            if existing.config == desired:
                continue
            diff = {
                key: getattr(desired, key)
                for key in desired.__dataclass_fields__
                if getattr(existing.config, key) != getattr(desired, key)
            }
            existing.update_config(**diff)
            summary["models"]["changed"].append(mid)

        # 优先级 / 默认 / 子代理注册表按文件应用
        self._type_priorities = parsed.type_priorities
        self._sub_agents = parsed.sub_agents
        default_changed = parsed.default_chat != self._default_chat
        self._default_chat = parsed.default_chat
        summary["default_chat"] = self._default_chat

        self._register_unknown_models()
        summary["ok"] = True
        summary["switched"] = self._resync_runtime_client(default_changed)
        self._load_error = ""
        changed_total = (
            sum(len(v) for v in summary["providers"].values())
            + sum(len(v) for v in summary["models"].values())
        )
        if changed_total or default_changed:
            info(
                f"LLM 配置已热重载：供应商 +{len(summary['providers']['added'])}"
                f"/-{len(summary['providers']['removed'])}/~{len(summary['providers']['changed'])}，"
                f"模型 +{len(summary['models']['added'])}/-{len(summary['models']['removed'])}"
                f"/~{len(summary['models']['changed'])}"
                f"{'，默认模型已切换' if summary['switched'] else ''}",
                tag="模型",
            )
        return summary

    def _resync_runtime_client(self, default_changed: bool) -> bool:
        """配置变动后校正运行时活跃客户端，支持默认切换及活跃模型消失或停用。

        配置原地更新（update_config）的客户端引用仍有效，无需切换。
        """
        try:
            from agent.runtime.singleton import get_runtime
            rt = get_runtime()
            if rt is None or not self._clients:
                return False
            current = getattr(rt.llm, "config", None)
            current_name = current.name if current is not None else ""
            current_client = self._clients.get(current_name)
            active_gone = current_client is None or not current_client.config.enabled
            if not default_changed and not active_gone:
                return False
            rt.llm = self.get_default()
            info(f"默认对话客户端已切换为: {rt.llm.config.name}", tag="模型")
            return True
        except Exception:
            log("_resync_runtime_client 异常已忽略", "DEBUG", tag="模型")
            return False

    # ------------------------------------------------------------------
    # 按类型/能力查找（按 type_priorities 顺序）
    # ------------------------------------------------------------------

    def _iter_by_type(self, model_type: ModelType) -> List[str]:
        """返回某类型的模型 ID 优先级列表。"""
        return self._type_priorities.get(model_type.value, [])

    def get_by_type(
        self,
        model_type: ModelType,
        *,
        require_tools: bool = False,
        require_vision: bool = False,
    ) -> Optional[LLMClient]:
        """按类型获取最高优先级的客户端（跳过已停用模型）。"""
        for mid in self._iter_by_type(model_type):
            client = self._clients.get(mid)
            if not client or not client.config.enabled:
                continue
            if require_tools and not client.config.supports_tools:
                continue
            if require_vision and not client.config.supports_vision:
                continue
            return client
        return None

    def get_all_by_type(self, model_type: ModelType) -> List[LLMClient]:
        """获取指定类型的已启用客户端（按配置优先级）。"""
        result: List[LLMClient] = []
        for mid in self._iter_by_type(model_type):
            client = self._clients.get(mid)
            if client and client.config.enabled:
                result.append(client)
        return result

    def get_client_by_id(self, model_id: str) -> Optional[LLMClient]:
        """按模型 ID 获取客户端（不存在或已停用返回 None）。"""
        client = self._clients.get(model_id)
        if client is not None and client.config.enabled:
            return client
        return None

    def get_chat_client(self, *, require_tools: bool = False) -> Optional[LLMClient]:
        return self.get_by_type(ModelType.CHAT, require_tools=require_tools)

    def get_vision_client(self) -> Optional[LLMClient]:
        """获取最高优先级的视觉模型（按 vision 优先级列表顺序）。"""
        return self.get_by_type(ModelType.VISION)

    def get_embedding_client(self, purpose: str = "text") -> Optional[LLMClient]:
        """按用途域获取 embedding 客户端。

        purpose="text"（记忆/对话等文本域）与 "vision"（贴纸/图片等视觉域）
        分别由配置键 embedding_text_model / embedding_vision_model 指定模型；
        未配置时统一回落到 embedding 类型优先级首位（退化为单模型行为）。
        """
        from core.config import get_config
        configured = str(get_config(f"embedding_{purpose}_model", "") or "").strip()
        if configured:
            client = self._clients.get(configured)
            if (
                client and client.config.enabled
                and ModelType.EMBEDDING.value in client.config.model_types
            ):
                return client
            warning(
                f"embedding_{purpose}_model={configured} 未找到或不是 embedding 模型，"
                f"回落到类型优先级", tag="模型",
            )
        return self.get_by_type(ModelType.EMBEDDING)

    def get_rerank_client(self) -> Optional[LLMClient]:
        return self.get_by_type(ModelType.RERANK)

    def get_media_client(self, model_type: str = "") -> Optional["MediaClient"]:
        """按模型类型获取对应凭据的 MediaClient。

        指定 model_type 时从该类型的优先级列表取凭据；
        未指定时按 asr → tts → video → music → rerank 顺序取首个可用。
        """
        from agent.llm.media_client import MediaClient
        search_types = [model_type] if model_type else ["asr", "tts", "video", "music", "rerank"]
        for mt in search_types:
            for mid in self._type_priorities.get(mt, []):
                client = self._clients.get(mid)
                if not client or not client.config.enabled:
                    continue
                return MediaClient.from_config(client.config)
        return None

    def get_image_gen_client(self) -> Optional["MediaClient"]:
        """获取图片生成专用 MediaClient（使用 image_gen 模型的凭据）。"""
        return self.get_media_client("image_gen")

    def get_asr_model(self) -> Optional[str]:
        return self._find_model_by_type("asr")

    def get_tts_model(self) -> Optional[str]:
        return self._find_model_by_type("tts")

    def get_video_model(self) -> Optional[str]:
        return self._find_model_by_type("video")

    def get_music_model(self) -> Optional[str]:
        return self._find_model_by_type("music")

    def get_rerank_model(self) -> Optional[str]:
        return self._find_model_by_type("rerank")

    def get_image_gen_model(self) -> Optional[str]:
        return self._find_model_by_type("image_gen")

    def get_image_edit_client(self) -> Optional["MediaClient"]:
        """获取图片编辑专用 MediaClient（使用 image_edit 模型的凭据）。"""
        return self.get_media_client("image_edit")

    def get_image_edit_model(self) -> Optional[str]:
        return self._find_model_by_type("image_edit")

    def _find_model_by_type(self, model_type: str, keyword: str = "") -> Optional[str]:
        priority = self._type_priorities.get(model_type, [])
        if keyword:
            for mid in priority:
                client = self._clients.get(mid)
                if not client or not client.config.enabled:
                    continue
                if keyword.lower() in client.config.model.lower() or keyword.lower() in mid.lower():
                    return client.config.model
        for mid in priority:
            client = self._clients.get(mid)
            if client and client.config.enabled:
                return client.config.model
        return None

    def get_fallback_clients(
        self,
        *,
        model_type: ModelType = ModelType.CHAT,
        exclude: Optional[str] = None,
        require_tools: bool = False,
        require_vision: bool = False,
    ) -> List[LLMClient]:
        """按类型获取符合请求能力的有序回退候选，跳过已停用模型。"""
        result: List[LLMClient] = []
        for mid in self._iter_by_type(model_type):
            if mid == exclude:
                continue
            client = self._clients.get(mid)
            if not client or not client.config.enabled:
                continue
            if require_tools and not client.config.supports_tools:
                continue
            if require_vision and not client.config.supports_vision:
                continue
            result.append(client)
        return result

    async def chat_with_fallback(
        self,
        messages: List[Dict[str, Any]],
        *,
        options: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        client: Optional[LLMClient] = None,
        max_retries: int = 2,
        timeout: float = 120.0,
        purpose: str = "internal",
        stream: bool = False,
        record_usage: bool = True,
        model_type: ModelType = ModelType.CHAT,
        allow_fallback: bool = True,
        previous_failure: tuple[LLMClient, Exception] | None = None,
        request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        """带重试和模型回退的统一聊天调用。

        每个候选拥有独立预算（至少覆盖 客户端超时 × (重试次数+1) + 退避冗余），
        避免慢模型首轮调用吃满共享预算，导致重试与回退链同时失效。
        timeout 参数既是单个候选的预算下限，也是单次尝试的超时上限
        （与客户端 timeout 配置取小者生效）——调用方为轻量任务声明的
        更短超时（如审批裁决 15s）会真实生效，不被客户端配置覆盖。

        purpose 是固定的功能名称，用于失败、重试、回退日志及用量统计，不放入用户输入或凭据。
        record_usage=False 用于调用方自行记账的场景（主对话路径的记账权威是
        ModelInvoker.invoke——其 scope 解析链覆盖消息实体维度，本层只有
        ContextVar 维度，双写会导致缓存统计与成本账本全部翻倍）。

        stream=True 走流式通道：空闲窗口（客户端超时配置）内无任何新片段才判
        超时，思考/输出期间不设墙钟——深度思考模型的内部调用不再被整段掐断。
        deadline 仅在尝试开始前/重试决策时检查，不限制单次流的总时长。

        previous_failure 接续调用方已发生的失败：不可重试的客户端不重复请求，
        直接沿用本层候选回退与原始异常传播；瞬态失败仍可恢复。仅作用于本次调用，
        不修改默认模型或下一次调用的优先级。

        Model Experience:
        - 模型看到什么：无 prompt 层变化，仅调用通道（流式）差异。
        - token 影响：流式不改变 token 用量，usage 同口径回传。
        - 缓存影响：内部调用为独立请求，不触碰主对话前缀层。
        """
        from agent.llm.resilience import classify_llm_error

        primary = client or self.get_default()
        source = " ".join(purpose.split())[:96] or "internal"
        candidates = [primary]
        if allow_fallback and fallback_enabled(model_type):
            candidates.extend(self.get_fallback_clients(
                model_type=model_type, exclude=primary.config.name,
                require_tools=bool(tools), require_vision=self._messages_contain_images(messages),
            ))
        last_exc: Optional[Exception] = None
        first_exc: Optional[Exception] = None
        index = 0
        while index < len(candidates):
            candidate = candidates[index]
            label = f"LLM [{candidate.config.name}] 用途={source}"
            # 候选独立预算：挂起型失败（慢到触发单次超时）也必须留足
            # 重试退避与后续回退的空间
            candidate_budget = max(
                timeout,
                candidate.config.timeout * (max(0, max_retries) + 1)
                + 30.0 * max(0, max_retries),
            )
            deadline = asyncio.get_running_loop().time() + candidate_budget
            # 跨供应商回退：cache_control 断点是 Anthropic 专属字段，
            # 非 Anthropic 候选必须收到剥离副本（原列表与调用方共享，禁止原地改）
            candidate_messages = self._messages_for_candidate(candidate, messages)
            if index:
                info(
                    f"{label} 尝试回退至 {candidate.config.model}",
                    tag="模型",
                )
            try:
                if (previous_failure is not None and candidate is previous_failure[0]
                        and not classify_llm_error(previous_failure[1]).retryable):
                    raise previous_failure[1]
                result = await self._chat_candidate(
                    candidate,
                    candidate_messages,
                    label=label,
                    options=options,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_retries=max_retries,
                    deadline=deadline,
                    request_observer=request_observer,
                    timeout=timeout,
                    stream=stream,
                )
                if index:
                    info(f"{label} 回退成功", tag="模型")
                if record_usage:
                    self._record_internal_usage(result, candidate, purpose)
                return result
            except LLMNotConfiguredError:
                raise
            except Exception as exc:
                last_exc = exc
                if first_exc is None:
                    first_exc = exc
                # TimeoutError 等异常 str() 为空，补类型名保证日志可诊断
                safe = self.safe_error(exc, candidate) or type(exc).__name__
                warning(
                    f"{label} 最终失败: "
                    f"{type(exc).__name__}: {safe}",
                    tag="模型",
                )
                # 上下文超限：窗口不大于当前失败者的候选必然同样溢出，
                # 跳过它们直达更大窗口候选（无则快速失败，交由调用方压缩重试）
                from agent.llm.resilience import next_fallback_index
                nxt = next_fallback_index(exc, candidate, candidates, index + 1)
                if nxt is None:
                    break
                if nxt > index + 1:
                    skipped = [c.config.name for c in candidates[index + 1:nxt]]
                    info(
                        f"{label} 跳过窗口不更大的候选: {', '.join(skipped)}",
                        tag="模型",
                    )
                index = nxt
                continue

        # 全部候选失败：抛第一个异常（主因——主模型失败才触发回退链），
        # 末位候选的异常往往只是连带表象（如回退模型窗口更小的溢出），
        # 上层按异常类型做控制流决策，必须以主因为准
        if last_exc is not None and first_exc is None:
            first_exc = last_exc
        if first_exc is not None:
            raise first_exc
        raise RuntimeError("没有可用的 LLM 候选模型")

    @staticmethod
    def _record_internal_usage(result: ChatResult, client: LLMClient, purpose: str) -> None:
        """把内部辅助调用的 usage 记入缓存命中统计与 scope 成本账本（fail-open）。

        与 ModelInvoker.invoke 的主对话记账同口径；agent.llm 不顶层依赖
        agent.mind（避免循环引用），此处延迟导入。
        """
        if not result.usage:
            return
        try:
            from agent.context.cache_stats import cache_usage_tracker
            cache_usage_tracker.record(
                result.usage, kind=purpose,
                model=result.model or client.config.model,
            )
            from agent.mind.scope_usage import current_usage_scope, scope_usage_stats
            scope = current_usage_scope()
            if scope:
                scope_usage_stats.record(scope, purpose, result.usage)
        except Exception:
            pass  # 记账失败不影响调用结果

    @staticmethod
    def _messages_for_candidate(
        candidate: LLMClient,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """按候选供应商适配消息：非 Anthropic 候选剥离 Anthropic 专属字段副本。

        缓存断点由主模型（Anthropic 线）注入、签名思考块（thinking_blocks）
        随 assistant 消息保留，二者都是 Anthropic 协议字段；回退到 OpenAI 兼容
        端点时泄露可能被严格校验拒绝。reasoning_details 是 OpenRouter 风格
        字段，对非 Anthropic 候选保留。无 Anthropic 字段或非回退场景原样
        返回（零拷贝）。
        """
        from agent.llm.prompt_cache import count_breakpoints, strip_cache_control_copy

        if candidate.config.api_type == API_TYPE_ANTHROPIC:
            return messages
        has_breakpoints = count_breakpoints(messages) > 0
        has_thinking = any("thinking_blocks" in m for m in messages)
        if not has_breakpoints and not has_thinking:
            return messages
        info(
            f"回退候选 {candidate.config.name} 非 Anthropic 线，"
            "已剥离 Anthropic 专属字段（缓存断点/签名思考块）",
            tag="模型",
        )
        stripped: List[Dict[str, Any]] = (
            strip_cache_control_copy(messages) if has_breakpoints else messages
        )
        if has_thinking:
            stripped = [
                {k: v for k, v in msg.items() if k != "thinking_blocks"}
                if "thinking_blocks" in msg else msg
                for msg in stripped
            ]
        return stripped

    async def _chat_candidate(
        self,
        client: LLMClient,
        messages: List[Dict[str, Any]],
        *,
        label: str,
        options: Optional[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        max_retries: int,
        deadline: float,
        timeout: float,
        request_observer: RequestObservation | None = None,
        stream: bool = False,
    ) -> ChatResult:
        """在候选独立预算内调用单个候选，并按错误分类自适应重试。

        重试策略由 error_classifier 驱动：
        - 不可重试错误（auth/参数/上下文超限/模型不存在）立即抛出
        - 限流错误使用更长基础退避 + 抖动
        - 其余瞬态错误使用标准指数退避 + 抖动

        单次尝试超时取 min(调用方 timeout, 客户端 timeout 配置)——调用方为
        轻量任务声明的更短超时真实生效，客户端配置只作上限封顶。

        stream=True 走流式通道（空闲超时语义，见 _chat_candidate_stream）；
        流式失败同样进入本层重试/回退（整次调用重发）。
        """
        from agent.llm.resilience import ErrorCategory, classify_llm_error
        from agent.llm.retry import RETRY_AFTER_WAIT_CAP, jittered_backoff, parse_retry_after

        name = client.config.name
        attempt_cap = min(timeout, client.config.timeout)
        for attempt in range(max(0, max_retries) + 1):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"LLM [{name}] 候选预算耗尽")
            attempt_timeout = min(remaining, attempt_cap)
            try:
                if stream:
                    result = await self._chat_candidate_stream(
                        client,
                        messages,
                        options=options,
                        tools=tools,
                        tool_choice=tool_choice,
                        timeout=attempt_cap,
                        request_observer=request_observer,
                    )
                else:
                    observation = observation_kwargs(request_observer)
                    result = await asyncio.wait_for(
                        client.chat(
                            messages,
                            options=options,
                            tools=tools,
                            tool_choice=tool_choice, **observation,
                        ),
                        timeout=attempt_timeout,
                    )
                if result.finish_reason == "error":
                    raise RuntimeError("LLM 返回了无有效 choices/message 的响应")
                return result
            except LLMNotConfiguredError:
                raise
            except Exception as exc:
                # wait_for 超时 str() 为空，改写为带时长的可诊断消息
                if isinstance(exc, asyncio.TimeoutError) and not str(exc):
                    if stream:
                        exc = asyncio.TimeoutError(
                            f"流式空闲超时（{attempt_cap:.0f}s 无新片段）"
                        )
                    else:
                        exc = asyncio.TimeoutError(
                            f"单次调用超时（{attempt_timeout:.0f}s 未响应）"
                        )
                classified = classify_llm_error(exc)
                if not classified.retryable or attempt >= max_retries:
                    raise exc
                # 限流：优先采信服务端 Retry-After（不足时取本地估计的较大者），
                # 服务端要求等待超过采信上限则放弃当前候选转回退链；
                # 其余瞬态错误：标准指数退避（均带抖动）
                if classified.category == ErrorCategory.RATE_LIMIT:
                    delay = jittered_backoff(attempt + 1, base_delay=5.0, max_delay=60.0)
                    server_wait = parse_retry_after(exc)
                    if server_wait is not None:
                        if server_wait > RETRY_AFTER_WAIT_CAP:
                            safe = self.safe_error(exc, client) or type(exc).__name__
                            warning(
                                f"{label} 服务端限流要求等待 {server_wait:.0f}s "
                                f"（超过采信上限 {RETRY_AFTER_WAIT_CAP:.0f}s），"
                                f"放弃当前候选转回退: {type(exc).__name__}: {safe}",
                                tag="模型",
                            )
                            raise exc
                        delay = max(delay, server_wait)
                else:
                    delay = jittered_backoff(attempt + 1, base_delay=2.0, max_delay=30.0)
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= delay:
                    safe = self.safe_error(exc, client) or type(exc).__name__
                    raise asyncio.TimeoutError(
                        f"LLM [{name}] 重试预算不足，根因: "
                        f"{type(exc).__name__}: {safe}"
                    ) from exc
                warning(
                    f"{label} 调用失败 ({classified.category.value})，"
                    f"退避 {delay:.1f}s 后重试 {attempt + 1}/{max_retries}: "
                    f"{type(exc).__name__}: {self.safe_error(exc, client)}",
                    tag="模型",
                )
                await asyncio.sleep(delay)
        raise RuntimeError("LLM 重试流程异常退出")

    async def _chat_candidate_stream(
        self,
        client: LLMClient,
        messages: List[Dict[str, Any]],
        *,
        options: Optional[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        timeout: float,
        request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        """单次流式调用：每 chunk 空闲超时 + 总时长天花板双保险。

        空闲窗口 = min(调用方 timeout, 客户端 timeout 配置)（完全无响应才判死，
        思考/正文增量都算活动）。
        总时长天花板 = 空闲窗口 × 20：防端点以"周期性吐字节"的方式吊流
        （每 chunk 都有活动但永不结束），此时空闲超时失效、回退链不推进。
        """
        from agent.llm.stream_aggregate import aggregate_with_idle_timeout

        observation = observation_kwargs(request_observer)
        stream_gen = client.chat_stream(
            messages, options=options, tools=tools, tool_choice=tool_choice, **observation,
        )
        result = await aggregate_with_idle_timeout(
            stream_gen, idle_timeout=timeout,
            model=client.config.model, label=client.config.name,
        )
        if result.finish_reason == "error":
            raise RuntimeError("LLM 返回了无有效 choices/message 的响应")
        return result

    @staticmethod
    def _messages_contain_images(messages: List[Dict[str, Any]]) -> bool:
        for message in messages:
            content = message.get("content")
            if isinstance(content, list) and any(
                isinstance(part, dict)
                and part.get("type") in {"image", "image_url", "input_image"}
                for part in content
            ):
                return True
        return False

    def safe_error(self, exc: Exception, client: LLMClient) -> str:
        """错误消息脱敏：替换所有供应商 key（错误体可能夹带非当前客户端的凭证），
        再走统一脱敏管线兜底（URL 内联凭证等）。"""
        message = str(exc)
        seen_keys: set[str] = set()
        for prov in self._providers.values():
            if prov.api_key and prov.api_key not in seen_keys:
                seen_keys.add(prov.api_key)
                message = message.replace(prov.api_key, "****")
        # 兜底：当前客户端 key 可能来自非供应商来源（如环境变量）
        api_key = client.config.api_key
        if api_key and api_key not in seen_keys:
            message = message.replace(api_key, "****")
        from core.sanitizer import is_sanitize_enabled, sanitize_text
        if is_sanitize_enabled():
            message = sanitize_text(message)
        return message

    def get_models_summary(self) -> str:
        """生成所有可用模型及其能力的摘要（供系统提示词注入）。"""
        lines: List[str] = []
        seen: set[str] = set()
        for plist in self._type_priorities.values():
            for mid in plist:
                if mid in seen:
                    continue
                seen.add(mid)
                client = self._clients.get(mid)
                if not client:
                    continue
                caps: List[str] = list(client.config.model_types)
                if client.config.supports_vision:
                    caps.append("视觉理解")
                if client.config.supports_tools:
                    caps.append("工具调用")
                if client.config.supports_reasoning:
                    caps.append("深度思考")
                if client.config.reasoning_effort and client.config.reasoning_effort in client.reply_efforts.levels:
                    caps.append(f"思考等级:{client.config.reasoning_effort}")
                # 不标注"当前默认"：默认模型切换属动态状态，写进 stable 层文本
                # 会导致每次 switch_model 都击穿全部会话的缓存前缀；
                # 当前模型由 exec_context 的 [当前模型] 行动态呈现
                lines.append(
                    f"- {mid}: {client.config.model} [{', '.join(caps)}]"
                )
        return "\n".join(lines)

    def get_current_model_id(self) -> str:
        """当前默认对话模型 id（exec_context 动态展示用）。"""
        return self._default_chat

    # ------------------------------------------------------------------
    # 供应商 CRUD
    # ------------------------------------------------------------------

    def list_providers(self) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for pid in self._provider_order:
            prov = self._providers.get(pid)
            if not prov:
                continue
            model_count = sum(
                1 for c in self._clients.values() if c.config.provider_id == pid
            )
            d = prov.to_dict()
            d["model_count"] = model_count
            result.append(d)
        return result

    def get_provider(self, pid: str) -> Optional[ProviderConfig]:
        return self._providers.get(pid)

    @_config_write
    def add_provider(self, pid: str, **settings: Any) -> bool:
        """只新增供应商，持久化输入的密钥引用，再发布展开后的运行配置。"""
        from core.config import expand_env_refs

        if pid in self._providers:
            return False
        provider = ProviderConfig(id=pid, **settings)
        provider.name = provider.name or pid
        document = self._config_document(self._sub_agents)
        document["providers"].append({**provider.to_dict(include_model_order=True), "models": []})
        provider.api_key = expand_env_refs(provider.api_key)
        self._write_config(document)
        self._providers[pid] = provider
        self._provider_order.append(pid)
        return True

    @_config_write
    def create_provider(
        self,
        pid: str,
        name: str = "",
        base_url: str = "",
        api_key: str = "",
        api_type: str = "openai",
        proxy_mode: ProxyMode = "system",
        media_protocol: str = "",
    ) -> ProviderConfig:
        if pid in self._providers:
            warning(f"供应商 '{pid}' 已存在，将被覆盖", tag="模型")
        prov = ProviderConfig(
            id=pid, name=name or pid, base_url=base_url,
            api_key=api_key, api_type=api_type, proxy_mode=proxy_mode,
            media_protocol=media_protocol,
        )
        self._providers[pid] = prov
        if pid not in self._provider_order:
            self._provider_order.append(pid)
        return prov

    @_config_write
    def update_provider(self, pid: str, **kwargs: Any) -> bool:
        prov = self._providers.get(pid)
        if prov is None:
            return False
        allowed = {k: v for k, v in kwargs.items() if hasattr(prov, k) and k not in {"id", "model_order"}}
        from core.config import expand_env_refs

        if allowed.get("api_key") == prov.api_key:
            allowed.pop("api_key", None)
        updated = replace(prov, **allowed)
        document = self._config_document(self._sub_agents)
        row = next(row for row in document["providers"] if row["id"] == pid)
        row.update(allowed)
        updated.api_key = expand_env_refs(updated.api_key)
        self._write_config(document)
        self._providers[pid] = updated
        for client in self._clients.values():
            if client.config.provider_id != pid:
                continue
            client.update_config(
                base_url=updated.base_url,
                api_key=updated.api_key,
                api_type=updated.api_type,
                proxy_mode=updated.proxy_mode,
                media_protocol=updated.media_protocol,
            )
        return True

    @_config_write
    def remove_provider(self, pid: str) -> bool:
        if pid not in self._providers:
            return False
        mids_to_remove = [
            mid for mid, c in self._clients.items() if c.config.provider_id == pid
        ]
        for mid in mids_to_remove:
            self._remove_model_internal(mid)
        self._providers.pop(pid)
        if pid in self._provider_order:
            self._provider_order.remove(pid)
        self.save_config()
        info(f"供应商 '{pid}' 及其 {len(mids_to_remove)} 个模型已删除", tag="模型")
        return True

    # ------------------------------------------------------------------
    # 模型 CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _sync_priority_delta(
        priorities: dict[str, list[str]],
        model_id: str,
        old_types: set[str],
        cfg: LLMClientConfig,
    ) -> None:
        """按模型能力变化增量同步类型/vision 优先级列表成员。"""
        new_types = set(cfg.routing_types)
        for mt in old_types - new_types:
            plist = priorities.get(mt, [])
            if model_id in plist:
                plist.remove(model_id)
        for mt in new_types - old_types:
            plist = priorities.setdefault(mt, [])
            if model_id not in plist:
                plist.append(model_id)

    def create_model(
        self,
        provider_id: str,
        model_id: str,
        model: str = "",
        **kwargs: Any,
    ) -> Optional[LLMClient]:
        """在内存中构造或替换模型，供调用方组合配置。"""
        return self._create_model(provider_id, model_id, model, kwargs, persist_new=False)

    def add_model(self, provider_id: str, model_id: str, model: str = "", **settings: Any) -> bool:
        """新增且持久化模型、优先级和默认模型，已有模型保留原配置。"""
        return self._create_model(provider_id, model_id, model, settings, persist_new=True) is not None

    @_config_write
    def copy_model(self, provider_id: str, source_id: str, new_id: str, model: str | None = None) -> bool:
        """以独立配置复制指定模型，副本在供应商列表中紧随原项。"""
        source = self._clients.get(source_id)
        if source is None or source.config.provider_id != provider_id:
            raise KeyError(source_id)
        if not new_id.strip() or new_id in self._clients:
            return False
        cfg = replace(deepcopy(source.config), name=new_id, model=source.config.model if model is None else model)
        self._install_model(cfg, set(), persist_new=True, copy_from=source_id)
        return True

    @_config_write
    def _create_model(
        self, provider_id: str, model_id: str, model: str, kwargs: dict[str, Any], *, persist_new: bool,
    ) -> Optional[LLMClient]:
        prov = self._providers.get(provider_id)
        if prov is None:
            warning(f"供应商 '{provider_id}' 不存在", tag="模型")
            return None
        old = self._clients.get(model_id)
        if old is not None:
            if persist_new:
                return None
            warning(f"模型 '{model_id}' 已存在，将被覆盖", tag="模型")
        old_types = set(old.config.routing_types) if old is not None else set()

        if "media_protocol" in kwargs:
            kwargs.setdefault("media_protocol_override", kwargs.pop("media_protocol"))
        cfg = LLMClientConfig.from_provider(prov, model_id, {**kwargs, "model": model})
        if persist_new:
            validate_reply_defaults(cfg)
        return self._install_model(cfg, old_types, persist_new=persist_new)

    def _install_model(
        self, cfg: LLMClientConfig, old_types: set[str], *, persist_new: bool, copy_from: str | None = None,
    ) -> LLMClient:
        """在配置写锁内准备路由，待持久化成功后注册客户端。"""
        model_id = cfg.name
        priorities = {kind: ids.copy() for kind, ids in self._type_priorities.items()}
        self._sync_priority_delta(priorities, model_id, old_types, cfg)
        default = self._default_chat
        if not default and cfg.can_be_default_chat:
            default = model_id
        if persist_new:
            document = self._config_document(self._sub_agents)
            prov = self._providers[cfg.provider_id]
            provider_row = next(row for row in document["providers"] if row["id"] == prov.id)
            if copy_from is None:
                provider_row["models"].append(cfg.to_model_dict())
            else:
                source_row = next(row for row in provider_row["models"] if row["id"] == copy_from)
                entry = {**source_row, "id": model_id, "name": model_id}
                if cfg.model != self._clients[copy_from].config.model:
                    entry["model"] = cfg.model
                provider_row["models"].append(entry)
                order = self._provider_model_ids(prov)
                order.insert(order.index(copy_from) + 1, model_id)
                provider_row["model_order"] = order
            document.update(type_priorities=priorities, default_chat=default)
            self._write_config(document)
            if copy_from is not None:
                prov.model_order = provider_row["model_order"]
        client = LLMClient(config=cfg)
        self._clients[model_id] = client
        self._type_priorities = priorities
        self._default_chat = default
        if "chat" in cfg.model_types and not cfg.supports_tools:
            warning(f"对话模型 '{model_id}' 未启用工具调用（supports_tools=False），不能作为默认对话模型", tag="模型")
        return client

    def get_client(self, name: str) -> Optional[LLMClient]:
        return self._clients.get(name)

    def get_enabled_client(self, name: str) -> Optional[LLMClient]:
        """执行路径查询：模型不存在或已停用时返回 None（调用方回退默认）。"""
        client = self._clients.get(name)
        if client is None or not client.config.enabled:
            return None
        return client

    def get_all_names(self) -> List[str]:
        """返回全部已注册模型 ID。"""
        return list(self._clients.keys())

    def clients_for_remote_model(self, model: str) -> list[LLMClient]:
        """返回声明了同一远端模型名的启用配置，保留各自的供应商账号。"""
        return [client for client in self._clients.values() if client.config.enabled and client.config.model == model]

    def resolve_client(self, model: str) -> Optional[LLMClient]:
        """按模型 ID 或原始模型名解析客户端。

        优先级：精确匹配客户端 ID → 精确匹配 config.model →
        在 chat 优先级中寻找同名原始模型。
        """
        name = (model or "").strip()
        if not name:
            return None
        direct = self._clients.get(name)
        if direct is not None and direct.config.enabled:
            return direct
        matches = self.clients_for_remote_model(name)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            for mid in self._type_priorities.get("chat", []):
                client = self._clients.get(mid)
                if (
                    client is not None and client.config.enabled
                    and client.config.model == name
                ):
                    return client
            return matches[0]
        return None

    def get_default(self) -> LLMClient:
        """按 chat 优先级列表顺序返回第一个可用的对话模型（跳过已停用）。

        优先选择 supports_tools 的模型，若无则回退到任意 chat 模型。
        """
        configured = self._clients.get(self._default_chat)
        if configured is not None and configured.config.can_be_default_chat:
            return configured
        chat_prio = self._type_priorities.get("chat", [])
        first_chat = None
        for mid in dict.fromkeys([*chat_prio, *self._clients]):
            client = self.get_enabled_client(mid)
            if client is None or not client.config.has_type(ModelType.CHAT):
                continue
            if client.config.supports_tools:
                return client
            first_chat = first_chat or client
        if first_chat is not None:
            warning(f"默认模型 '{first_chat.config.name}' 不支持工具调用，功能将受限", tag="模型")
            return first_chat
        detail = f"（配置加载失败: {self._load_error}）" if self._load_error else ""
        warning(f"无可用 LLM 客户端{detail}，调用时将返回明确配置错误", tag="模型")
        if self._empty_client is None:
            self._empty_client = LLMClient(config=LLMClientConfig(name="_empty", base_url=""))
        return self._empty_client

    @_config_write
    def set_default(self, name: str) -> bool:
        """将模型移到 chat 优先级列表首位，使其成为默认对话模型。"""
        client = self._clients.get(name)
        if not client:
            warning(f"模型 '{name}' 不存在，无法设为默认", tag="模型")
            return False
        if not client.config.enabled:
            warning(f"模型 '{name}' 已停用，无法设为默认", tag="模型")
            return False
        if not client.config.can_be_default_chat:
            warning(f"默认对话模型需要 chat 和工具调用能力: {name}", tag="模型")
            return False
        order = list(dict.fromkeys([name, *self._type_priorities.get("chat", [])]))
        self._persist_priority("chat", order, activate=True)
        info(f"默认对话模型已设为: {name}（已移至 chat 优先级首位）", tag="模型")
        return True

    @_config_write
    def remove_model(self, model_id: str) -> bool:
        if model_id not in self._clients:
            return False
        self._remove_model_internal(model_id)
        self.save_config()
        info(f"模型 '{model_id}' 已删除", tag="模型")
        return True

    def _remove_model_internal(self, model_id: str) -> None:
        client = self._clients.pop(model_id, None)
        if client and (provider := self._providers.get(client.config.provider_id)):
            provider.model_order = [mid for mid in provider.model_order if mid != model_id]
        for plist in self._type_priorities.values():
            if model_id in plist:
                plist.remove(model_id)
        if self._default_chat == model_id:
            chat_prio = self._type_priorities.get("chat", [])
            self._default_chat = chat_prio[0] if chat_prio else ""

    async def generate_thinking(
        self, model_id: str, *, provider_id: str | None = None, regenerate: bool = False, effort: str | None = None,
    ) -> dict[str, Any]:
        """在锁外检测，提交前核对同一配置快照。供应商批量操作只补齐缺失的协约。"""
        with self._config_lock:
            client = self.get_enabled_client(model_id)
            if client is None or "chat" not in client.config.model_types:
                raise ValueError("请选择已启用的对话模型")
            cfg = deepcopy(client.config)
            if provider_id is not None and cfg.provider_id != provider_id:
                raise ValueError("模型所属供应商已变化")
            protocol = client.active_chat_protocol
            if cfg.thinking:
                if not cfg.thinking_endpoint or provider_id is not None:
                    raise ValueError("模型已有思考协约，未覆盖")
                if cfg.thinking_for(protocol) and not regenerate and effort is None:
                    raise ValueError("模型已有思考协约，请在模型配置中重新生成")
            if model_id in self._probing_models:
                raise ValueError("该模型正在验证思考协约")
            self._probing_models.add(model_id)
        try:
            levels = await detect_efforts(cfg, protocol, effort)
            with self._config_lock:
                current = self.get_enabled_client(model_id)
                if current is not client or client.config != cfg or client.active_chat_protocol != protocol:
                    raise ValueError("验证期间模型配置已变化，请重新生成")
                # 兼容旧界面提交的单档验证，不扩大其付费请求范围。
                if effort is not None:
                    levels = (*client.reply_efforts.levels, *levels)
                desired = replace(cfg, thinking=standard_thinking(levels), thinking_endpoint=endpoint_key(cfg, protocol))
                choices = effort_choices(desired, protocol)
                if len(choices.levels) < 2:
                    desired.reply_reasoning_auto = False
                self._write_config(self._config_document(self._sub_agents, updated_model=desired))
                client.update_config(
                    thinking=desired.thinking, thinking_endpoint=desired.thinking_endpoint,
                    reply_reasoning_auto=desired.reply_reasoning_auto,
                )
                return {"thinking": desired.thinking, "reply_reasoning_auto": desired.reply_reasoning_auto,
                        **choices.fields()}
        finally:
            with self._config_lock:
                self._probing_models.discard(model_id)

    @_config_write
    def update_model(self, model_id: str, **kwargs: Any) -> bool:
        client = self._clients.get(model_id)
        if client is None:
            return False
        old_types = set(client.config.routing_types)
        if "media_protocol" in kwargs:
            kwargs.setdefault("media_protocol_override", kwargs.pop("media_protocol"))
        allowed = set(LLMClientConfig.__dataclass_fields__) - {
            "name", "provider_id", "base_url", "api_key", "api_type", "proxy_mode", "thinking_endpoint",
        }
        changes = {k: v for k, v in kwargs.items() if k in allowed and getattr(client.config, k) != v}
        if "thinking" in changes:
            changes["thinking_endpoint"] = ""
        desired = replace(client.config, **changes)
        defaults_only = changes.keys() <= REASONING_FIELDS
        protocol = client.active_chat_protocol if defaults_only else desired.resolved_chat_protocol
        if (client.config.reply_reasoning_auto and desired.reply_reasoning_auto
                and len(effort_choices(desired, protocol).levels) < 2):
            desired.reply_reasoning_auto = changes["reply_reasoning_auto"] = False
        validate_reply_defaults(desired, client.config, protocol=protocol)
        priorities = {kind: ids.copy() for kind, ids in self._type_priorities.items()}
        self._sync_priority_delta(priorities, model_id, old_types, desired)
        document = self._config_document(self._sub_agents, updated_model=desired)
        default = self._default_chat
        if default == model_id and not desired.can_be_default_chat:
            default = next((mid for mid in priorities.get("chat", [])
                            if mid != model_id and self._clients[mid].config.can_be_default_chat), "")
        elif not default and desired.can_be_default_chat:
            default = model_id
        document.update(type_priorities=priorities, default_chat=default)
        self._write_config(document)
        client.update_config(**changes)
        self._type_priorities = priorities
        self._default_chat = default
        if not desired.can_be_default_chat:
            self._switch_ineligible_chat(model_id)
        return True

    @_config_write
    def rename_model(self, old_id: str, new_id: str) -> bool:
        if old_id not in self._clients or new_id in self._clients or not new_id.strip():
            return False

        def remap(ids: list[str]) -> list[str]:
            return [new_id if mid == old_id else mid for mid in ids]

        profiles = {name: replace(p, models=remap(p.models)) if old_id in p.models else p
                    for name, p in self._sub_agents.items()}
        priorities = {kind: remap(ids) for kind, ids in self._type_priorities.items()}
        default = new_id if self._default_chat == old_id else self._default_chat
        document = self._config_document(profiles)
        client = self._clients[old_id]
        provider = self._providers[client.config.provider_id]
        row = next(p for p in document["providers"] if p["id"] == provider.id)
        model = next(m for m in row["models"] if m["id"] == old_id)
        model.update(id=new_id, name=new_id)
        order = remap(provider.model_order)
        if order:
            row["model_order"] = order
        document.update(type_priorities=priorities, default_chat=default)
        self._write_config(document)
        provider.model_order = order
        client.config.name = new_id
        self._clients = {new_id if mid == old_id else mid: c for mid, c in self._clients.items()}
        self._type_priorities = priorities
        self._default_chat = default
        self._sub_agents = profiles
        return True

    # ------------------------------------------------------------------
    # 优先级管理
    # ------------------------------------------------------------------

    @staticmethod
    def _query_model_cost(client: LLMClient) -> Dict[str, Any]:
        """查询 litellm 模型价格和上下文窗口信息，查不到返回空值。"""
        try:
            info = LLMClient.get_model_info(client.config.litellm_model)
            if not info:
                return {
                    "input_cost": None,
                    "output_cost": None,
                    "context_window": client.config.context_window or None,
                }
            input_cost = info.get("input_cost_per_token")
            output_cost = info.get("output_cost_per_token")
            return {
                "input_cost": round(input_cost * 1e6, 2) if input_cost else None,
                "output_cost": round(output_cost * 1e6, 2) if output_cost else None,
                "context_window": (
                    client.config.context_window
                    or info.get("max_input_tokens")
                ),
            }
        except Exception:
            return {"input_cost": None, "output_cost": None, "context_window": None}

    def get_type_priorities(self) -> Dict[str, List[Dict[str, Any]]]:
        """返回所有类型的优先级列表（含模型详情和价格信息）。

        is_default 仅在 chat 类型中标记（排在首位的即为默认对话模型），
        其他类型统一按列表顺序决定优先级，无独立的"默认"概念。
        价格单位：$/M tokens（每百万 token 的美元价格）。
        """
        default_chat = self.get_default().config.name if self._clients else ""
        cost_cache: Dict[str, Dict[str, Any]] = {}
        result: Dict[str, List[Dict[str, Any]]] = {}
        for mt, mids in self._type_priorities.items():
            items: List[Dict[str, Any]] = []
            for mid in mids:
                client = self._clients.get(mid)
                if not client:
                    continue
                item = self._model_detail_item(mid, client, cost_cache)
                item["is_default"] = mt == "chat" and mid == default_chat
                items.append(item)
            result[mt] = items
        return result

    def _model_detail_item(
        self,
        mid: str,
        client: LLMClient,
        cost_cache: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        """模型详情条目（优先级列表共享）。"""
        if mid not in cost_cache:
            cost_cache[mid] = self._query_model_cost(client)
        provider = self._providers.get(client.config.provider_id)
        choices = client.reply_efforts
        return {
            "id": mid,
            "model": client.config.model,
            "provider_id": client.config.provider_id,
            "provider_name": provider.name if provider is not None else "",
            "enabled": client.config.enabled,
            "supports_vision": client.config.supports_vision,
            "supports_tools": client.config.supports_tools,
            "supports_reasoning": client.config.supports_reasoning,
            "reasoning_effort": client.config.reasoning_effort if client.config.reasoning_effort in choices.levels else "",
            "reply_reasoning_auto": client.config.reply_reasoning_auto and len(choices.levels) >= 2,
            "reply_reasoning_auto_rounds": client.config.reply_reasoning_auto_rounds,
            **choices.fields(),
            "api_type": client.config.api_type,
            **cost_cache[mid],
        }

    @_config_write
    def set_type_priority(self, model_type: str, model_ids: List[str]) -> None:
        """设置某类型的完整优先级顺序。"""
        current = self._type_priorities.get(model_type, [])
        valid = [mid for mid in dict.fromkeys([*model_ids, *current])
                 if mid in self._clients and model_type in self._clients[mid].config.routing_types]
        self._persist_priority(model_type, valid)

    @_config_write
    def move_model_priority(self, model_type: str, model_id: str, direction: int) -> bool:
        """在类型优先级列表中上移(-1)/下移(+1)。"""
        plist = list(self._type_priorities.get(model_type, []))
        try:
            idx = plist.index(model_id)
        except ValueError:
            return False
        new_idx = idx + direction
        if new_idx < 0 or new_idx >= len(plist):
            return False
        plist[idx], plist[new_idx] = plist[new_idx], plist[idx]
        self._persist_priority(model_type, plist)
        return True

    def _persist_priority(self, model_type: str, order: list[str], *, activate: bool = False) -> None:
        """一次保存能力顺序和默认对话模型，写入成功才切换运行时。"""
        priorities = {**self._type_priorities, model_type: order}
        default = self._default_chat
        if model_type == "chat":
            default = next((mid for mid in order if self._clients[mid].config.can_be_default_chat), "")
        document = self._config_document(self._sub_agents)
        document.update(type_priorities=priorities, default_chat=default)
        self._write_config(document)
        changed = default != self._default_chat
        self._type_priorities = priorities
        self._default_chat = default
        if changed or activate:
            self._resync_runtime_client(default_changed=True)

    def _switch_ineligible_chat(self, model_id: str) -> None:
        """当前对话模型停用或失去对话能力后，热切换到新的默认客户端。"""
        try:
            from agent.runtime.singleton import get_runtime
            rt = get_runtime()
            if rt is None:
                return
            current = getattr(rt.llm, "config", None)
            if current is None or current.name != model_id:
                return
            rt.llm = self.get_default()
            info(f"模型 '{model_id}' 的对话能力已更新，已重新选择默认客户端", tag="模型")
        except Exception:
            log("默认对话客户端热切换失败", "DEBUG")

    def _provider_model_ids(self, provider: ProviderConfig) -> list[str]:
        remaining = dict.fromkeys(mid for mid, c in self._clients.items() if c.config.provider_id == provider.id)
        ordered = []
        for mid in provider.model_order:
            if mid in remaining:
                ordered.append(mid)
                del remaining[mid]
        return [*ordered, *remaining]

    @_config_write
    def set_provider_model_order(self, provider_id: str, expected: list[str], model_ids: list[str]) -> bool:
        """仅当列表仍与编辑时一致时，原子保存供应商展示顺序。"""
        provider = self._providers[provider_id]
        current = self._provider_model_ids(provider)
        if model_ids == current:
            return True
        if current != expected or len(current) != len(model_ids) or set(current) != set(model_ids):
            return False
        document = self._config_document(self._sub_agents)
        row = next(p for p in document["providers"] if p["id"] == provider_id)
        row["model_order"] = model_ids
        self._write_config(document)
        provider.model_order = model_ids.copy()
        return True

    def get_provider_models(self, provider_id: str) -> List[Dict[str, Any]]:
        """按供应商的展示顺序返回模型配置与价格。"""
        with self._config_lock:
            provider = self._providers.get(provider_id)
            if provider is None:
                return []
            clients = [self._clients[mid] for mid in self._provider_model_ids(provider)]
            default_chat = self.get_default().config.name if self._clients else ""
        result: List[Dict[str, Any]] = []
        for client in clients:
            d = client.config.to_model_dict()
            d.pop("thinking_endpoint", None)
            d.update(client.reply_efforts.fields())
            d["media_protocol"] = client.config.effective_media_protocol
            d["enabled"] = client.config.enabled
            d["is_default"] = (client.config.name == default_chat
                               and "chat" in client.config.model_types)
            d.update(self._query_model_cost(client))
            result.append(d)
        return result

    # ------------------------------------------------------------------
    # 子代理统一注册表（内置难度档 + 自定义档案）
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_pool(raw: Any) -> List[str]:
        """清洗模型池输入为去重字符串列表（不校验存在性，容忍悬空引用）。"""
        if not isinstance(raw, list):
            return []
        pool: List[str] = []
        for mid in raw:
            mid = str(mid)
            if mid and mid not in pool:
                pool.append(mid)
        return pool

    def _validate_sub_agent_model(self, model_id: str) -> Optional[str]:
        """校验模型可用于子代理，返回错误描述或 None（须存在且为 chat 类型）。"""
        client = self._clients.get(model_id)
        if client is None:
            return f"模型 '{model_id}' 不存在"
        if "chat" not in client.config.model_types:
            return f"模型 '{model_id}' 不是 chat 类型"
        return None

    def _validate_pool(self, models: List[str]) -> Optional[str]:
        """校证候选池全部可用，返回首个错误描述或 None。"""
        for mid in models:
            if err := self._validate_sub_agent_model(mid):
                return err
        return None

    def list_sub_agents(self) -> List[Dict[str, Any]]:
        """返回全部子代理档案（内置难度档在前，含模型可用性与执行面）。"""
        result: List[Dict[str, Any]] = []
        for profile in self._sub_agents.values():
            first_available = next(
                (mid for mid in profile.models
                 if (c := self._clients.get(mid)) is not None and c.config.enabled),
                None,
            )
            result.append({
                "name": profile.name,
                "models": list(profile.models),
                "description": profile.description,
                "tier": profile.tier,
                "builtin": profile.tier > 0,
                "instructions": profile.facets.instructions,
                "tool_tags": list(profile.facets.tool_tags),
                "blocked_tools": list(profile.facets.blocked_tools),
                "output_schema": profile.facets.output_schema,
                "first_available": first_available,
                "model_missing": any(mid not in self._clients for mid in profile.models),
                "model_enabled": first_available is not None,
            })
        return result

    def _persist_sub_agent(self, name: str, profile: Optional[SubAgentProfile]) -> None:
        """档案写盘成功后发布新注册表，写入失败保留可重试的原状态。"""
        updated = self._sub_agents.copy()
        if profile is None:
            updated.pop(name, None)
        else:
            updated[name] = profile
        if not self.save_config(sub_agents=updated):
            raise OSError("子代理档案保存失败，请重试")
        self._sub_agents = updated

    @_config_write
    def create_sub_agent(
        self,
        name: str,
        model_id: str,
        description: str = "",
        *,
        instructions: str = "",
        tool_tags: Any = None,
        blocked_tools: Any = None,
        output_schema: Any = None,
    ) -> tuple[bool, str]:
        """创建自定义子代理档案（校验名称唯一与模型合法性后持久化）。

        执行面（instructions/tool_tags/blocked_tools/output_schema）经
        AgentFacets 归一，非法 output_schema 直接拒绝（能力契约启动前检查）。
        """
        name = (name or "").strip()
        if name in BUILTIN_AGENT_NAMES:
            return False, (
                f"'{name}' 是内置难度档名称（difficulty 参数的映射目标），"
                "不可创建同名自定义档案；如需调整其模型池请用 update_sub_agent"
            )
        if not valid_sub_agent_name(name):
            return False, (
                "名称需以英文字母开头，仅含字母/数字/下划线/连字符，长度 1-32"
            )
        if name in self._sub_agents:
            return False, f"子代理档案 '{name}' 已存在"
        if err := self._validate_sub_agent_model(model_id):
            return False, err
        schema, schema_err = parse_output_schema(output_schema)
        if schema_err:
            return False, schema_err
        profile = SubAgentProfile(
            name=name, models=[model_id], description=description or "",
            facets=AgentFacets(
                instructions=normalize_instructions(instructions),
                tool_tags=normalize_tag_list(
                    tool_tags, max_items=MAX_TOOL_TAGS,
                ),
                blocked_tools=normalize_tag_list(
                    blocked_tools, max_items=MAX_BLOCKED_TOOLS,
                ),
                output_schema=schema,
            ),
        )
        self._persist_sub_agent(name, profile)
        info(f"子代理档案 '{name}' 已创建 (model={model_id})", tag="模型")
        return True, f"子代理档案 '{name}' 已创建，绑定模型 {model_id}"

    @_config_write
    def update_sub_agent(
        self,
        name: str,
        model_id: str = "",
        models: Optional[List[str]] = None,
        description: Optional[str] = None,
        *,
        instructions: Optional[str] = None,
        tool_tags: Any = None,
        blocked_tools: Any = None,
        output_schema: Any = None,
    ) -> tuple[bool, str]:
        """更新子代理档案（空参数保持原值）。

        models 显式列表整体替换候选池（内置难度档多模型、自定义档案
        降级链均由此设置）；model_id 为单模型快捷写法（与 models 互斥，后者优先）。
        执行面：instructions/output_schema 传 "clear" 清除；tool_tags/
        blocked_tools 传空列表清除（None = 不变）；内置难度档不收执行面
        （难度语义只是换模型，行为契约归自定义档案）。
        """
        profile = self._sub_agents.get((name or "").strip())
        if profile is None:
            return False, f"子代理档案 '{name}' 不存在"
        facet_update = any(x is not None for x in (
            instructions, tool_tags, blocked_tools, output_schema,
        ))
        if facet_update and profile.tier:
            return False, (
                f"'{name}' 是内置难度档（纯模型池），不支持执行面配置；"
                "专职守则/工具面/输出契约请建自定义档案"
            )
        profile = replace(profile, facets=replace(profile.facets))
        next_pool: Optional[List[str]] = None
        if models is not None:
            next_pool = self._clean_pool(models)
        elif model_id:
            next_pool = [model_id]
        if next_pool is not None:
            if err := self._validate_pool(next_pool):
                return False, err
            profile.models = next_pool
        if description is not None:
            profile.description = description
        if facet_update:
            schema, schema_err = (
                parse_output_schema(output_schema)
                if output_schema is not None and output_schema != "clear"
                else (None, None)
            )
            if schema_err:
                return False, schema_err
            if instructions is not None:
                profile.facets.instructions = (
                    "" if instructions == "clear" else normalize_instructions(instructions)
                )
            if tool_tags is not None:
                profile.facets.tool_tags = normalize_tag_list(
                    tool_tags, max_items=MAX_TOOL_TAGS,
                )
            if blocked_tools is not None:
                profile.facets.blocked_tools = normalize_tag_list(
                    blocked_tools, max_items=MAX_BLOCKED_TOOLS,
                )
            if output_schema is not None:
                profile.facets.output_schema = (
                    None if output_schema == "clear" else schema
                )
        self._persist_sub_agent(profile.name, profile)
        return True, f"子代理档案 '{name}' 已更新"

    @_config_write
    def remove_sub_agent(self, name: str) -> tuple[bool, str]:
        """删除自定义子代理档案（内置难度档受保护）。"""
        name = (name or "").strip()
        if name in BUILTIN_AGENT_NAMES:
            return False, (
                f"'{name}' 是内置难度档，不可删除；"
                "如需停用可清空其模型池（update_sub_agent(models=[])）"
            )
        if name not in self._sub_agents:
            return False, f"子代理档案 '{name}' 不存在"
        self._persist_sub_agent(name, None)
        info(f"子代理档案 '{name}' 已删除", tag="模型")
        return True, f"子代理档案 '{name}' 已删除"

    def get_sub_agent_profile(self, name: str) -> Optional[SubAgentProfile]:
        """按名称取子代理档案（含执行面；不存在返回 None）。

        委托侧（DelegationManager）消费档案的唯一入口——模型面走
        resolve_sub_agent_model，执行面从这里取。
        """
        return self._sub_agents.get((name or "").strip())

    def _first_enabled_in_pool(self, profile: SubAgentProfile) -> Optional[str]:
        """按池内顺序取首个存在且启用的模型。"""
        for mid in profile.models:
            client = self._clients.get(mid)
            if client is not None and client.config.enabled:
                return mid
        return None

    def resolve_sub_agent_model(self, name: str) -> Optional[str]:
        """子代理档案 → 模型 ID 的唯一映射入口（池走查）。

        档案不存在 / 池空或全不可用 → None。None 语义：调用方使用默认模型。
        """
        profile = self._sub_agents.get((name or "").strip())
        if profile is None:
            return None
        resolved = self._first_enabled_in_pool(profile)
        if resolved is None:
            warning(
                f"子代理档案 '{name}' 无可用模型（池 {profile.models}），回退默认模型",
                tag="模型",
            )
        return resolved

    def resolve_delegation_model(self, difficulty: Any) -> Optional[str]:
        """难度挡位 → 模型 ID 的映射入口（difficulty 是内置档案的语法糖）。

        difficulty 非法（非 1-3 整数）→ None；对应内置档案池空/全停用 →
        降挡（hard→medium→easy）；仍无可用 → None。None 语义：调用方使用默认模型。
        """
        try:
            tier = int(difficulty)
        except (TypeError, ValueError):
            return None
        if tier not in DIFFICULTY_AGENTS:
            return None
        for t in range(tier, 0, -1):
            profile = self._sub_agents.get(DIFFICULTY_AGENTS[t])
            if profile is None:
                continue
            resolved = self._first_enabled_in_pool(profile)
            if resolved is not None:
                return resolved
        return None

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------

    @property
    def default_name(self) -> str:
        return self._default_chat

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def all_model_ids(self) -> List[str]:
        """返回所有已配置模型的 ID 列表。"""
        return list(self._clients.keys())

    async def close(self) -> None:
        """关闭所有客户端持有的网络资源。"""
        clients = list(self._clients.values())
        if clients:
            await asyncio.gather(
                *(client.close() for client in clients),
                return_exceptions=True,
            )


# ------------------------------------------------------------------
# 全局单例
# ------------------------------------------------------------------

_manager: Optional[LLMManager] = None
_manager_lock = threading.Lock()


def get_llm_manager(config_path: str = _CONFIG_PATH) -> LLMManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = LLMManager(config_path=config_path)
    if str(_manager._config_path) != config_path:
        warning(
            f"get_llm_manager 已初始化 (config_path={_manager._config_path})，"
            f"忽略本次请求的 config_path={config_path}",
            tag="模型",
        )
    return _manager
