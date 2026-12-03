"""
统一实体注册系统 —— 项目的中央注册枢纽。

所有模块（工具、MCP 服务器、存储、LLM 模型等）统一以实体方式注册，
通过 EntityRegistry 发现、查询和调用。

实体分组（group）支持注册描述信息，供 AI 进行两级能力发现：
  Level 1: 实体目录（分组名、描述、工具数及工具自选的功能短句）
  Level 2: 查看具体分组的方法列表

模型可见：协作停止沿用中断回执，同步工具退出前不进入下一轮，收尾结果保留在工具链中。
Token：不新增模型调用；停止时复用已执行工具的真实结果。
缓存：不改变工具 schema 或稳定前缀。
"""
from __future__ import annotations

import asyncio
import difflib
import inspect
import json
import math
import re
import threading
import uuid
from abc import ABC
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Dict, List, Optional, Type

from pydantic import TypeAdapter, ValidationError

from core.cancellation import ToolCancelled, current_tool_deadline, get_execution_signal
from core.event_bus import EVENT_TRACE_CALL_END, EVENT_TRACE_CALL_START, event_bus
from core.exceptions import catch_exceptions
from core.log import log
from core.observation import ExecutionObservation
from core.registration import caller_module, record_mapping, record_undo
from core.sanitizer import sanitize_text
from core.tags import tag_label
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_results import extract_error_text, parse_tool_result_json, redact_tool_result

# ======================================================================
# JSON 容错修复
# ======================================================================

# 非法控制字符（\x00-\x1f 中排除 \t \n \r）
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


async def _run_sync_tool(name: str, func: Callable[..., Any], kwargs: Dict[str, Any]) -> Any:
    """同步工具无法取消线程；协作停止时等待其退出，避免会话先于副作用收尾。"""
    task = asyncio.create_task(asyncio.to_thread(func, **kwargs), name=f"tool.sync:{name}")

    def consume(done: asyncio.Task[Any]) -> None:
        if not done.cancelled() and done.exception() is not None:
            log(f"同步工具执行异常: {done.exception()}", "DEBUG", tag="实体")

    task.add_done_callback(consume)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        signal = get_execution_signal()
        if signal is not None and signal.cancelled:
            log(f"执行已停止，等待同步工具安全退出: {name}", tag="实体")
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                try:
                    receipt = _serialize_result(task.result())
                except Exception as exc:
                    receipt = error_from_exception(exc, action=f"工具 {name} 收尾")
                raise ToolCancelled(receipt) from None
        raise


def repair_json_arguments(arguments: str) -> str:
    """对 LLM 生成的 JSON 参数做常见容错修复。

    处理 LLM function calling 输出的高频格式错误：
    - 移除 } / ] 前的尾部逗号
    - 移除 // 单行注释
    - 移除非法控制字符

    注释与尾逗号清理仅在字符串字面量之外进行，
    避免破坏字符串值内容（如 URL 中的 //）。
    """
    if not arguments:
        return arguments

    out: List[str] = []
    i, n = 0, len(arguments)
    in_string = False
    while i < n:
        ch = arguments[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(arguments[i + 1])
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif ch == "/" and arguments[i + 1:i + 2] == "/":
            # 字符串外的 // 注释：跳过至行尾
            while i < n and arguments[i] not in "\r\n":
                i += 1
            continue
        elif ch == ",":
            # 字符串外的尾部逗号：下一个非空白字符是 } 或 ] 时丢弃
            j = i + 1
            while j < n and arguments[j] in " \t\r\n":
                j += 1
            if j < n and arguments[j] in "}]":
                i += 1
                continue
            out.append(ch)
        else:
            out.append(ch)
        i += 1

    return _CTRL_CHAR_RE.sub("", "".join(out))


# ======================================================================
# 类型定义
# ======================================================================


class EntityType(Enum):
    """实体类型"""
    SERVICE = "service"
    COMPONENT = "component"
    TOOL = "tool"
    MCP_SERVER = "mcp_server"
    STORAGE = "storage"
    MODEL = "model"
    PLUGIN = "plugin"
    DATABASE = "database"
    ADAPTER = "adapter"
    CUSTOM = "custom"


@dataclass
class ToolParam:
    """工具参数描述"""
    name: str
    description: str = ""
    type: str = "string"
    required: bool = True
    enum: Optional[List[str]] = None
    default: Any = inspect.Parameter.empty
    schema_extra: Optional[Dict[str, Any]] = None
    adapter: Optional[TypeAdapter[Any]] = field(default=None, repr=False, compare=False)


@dataclass
class EntityMetadata:
    """实体元数据

    同时支持完整实体（BaseEntity 子类实例）和轻量级实体（工具函数等）。
    ``meta`` 字典按实体类型存储专属数据：
    - TOOL:       {"params": [ToolParam(...)]}
    - MCP_SERVER: {"transport": "stdio|sse", "command": "...", "connected": bool}
    - MODEL:      {"mode": "web|local", "model_name": "...", "provider": "..."}
    - STORAGE:    {"backend": "sqlite|mongo|memory", "domains": [...]}
    """
    name: str
    entity_type: EntityType
    description: str = ""
    enabled: bool = True
    group: str = ""
    source: str = "builtin"
    owner: str = ""
    tags: List[str] = field(default_factory=list)
    # 显式配置分组（ConfigRegistry 组名）；空则按约定 entity/<group> 推导
    config_group_name: str = ""

    instance: Any = None
    entity_class: Optional[Type] = None

    func: Optional[Callable] = None
    is_async: bool = False

    meta: Dict[str, Any] = field(default_factory=dict)
    catalog_brief: str = ""

    @property
    def brief_description(self) -> str:
        """方法索引使用的单行说明，详细文档保留在注册定义中。"""
        text = (self.catalog_brief or self.description).strip().partition("\n")[0]
        return text if len(text) <= 100 else text[:99] + "…"

    @property
    def config_group(self) -> str:
        """实体配置分组（显式 config_group_name 优先，否则约定 entity/<group>）。"""
        if self.config_group_name:
            return self.config_group_name
        return f"entity/{self.group}" if self.group else ""

    @property
    def check_fn(self) -> Optional[Callable]:
        """工具门控前置检查函数（meta["check_fn"]），None 表示无门控。"""
        return self.meta.get("check_fn")

    @property
    def path_resolver(self) -> Optional[Callable[[str], Path]]:
        """工具文件参数的展示定位解析器，不参与执行或权限判断。"""
        return self.meta.get("path_resolver")

    @property
    def allow_sleep(self) -> bool:
        """工具是否允许沉睡（meta["allow_sleep"]）。"""
        return bool(self.meta.get("allow_sleep"))

    @property
    def sleep_brief(self) -> str:
        """工具沉睡时展示的简短描述（meta["sleep_brief"]）。"""
        return str(self.meta.get("sleep_brief") or "")

    def get_registered_apis(self) -> List[str]:
        """获取实体对外暴露的接口列表（优先取实例自身跟踪的 API 列表）"""
        if self.instance is not None:
            getter = getattr(self.instance, "get_registered_apis", None)
            if callable(getter):
                return list(getter())
        if self.entity_type == EntityType.TOOL and self.func is not None:
            return [self.name]
        return []

    def get_config(self, key: str, default: Any = None) -> Any:
        """获取实体绑定的配置值"""
        from core.config import ConfigManager
        return ConfigManager.get(key, default)

    def set_config(self, key: str, value: Any) -> None:
        """设置实体绑定的配置值"""
        from core.config import ConfigManager
        ConfigManager.set(key, value)

    def get_all_configs(self) -> Dict[str, Any]:
        """获取实体所属配置分组的所有配置项及其当前值（PASSWORD 类型掩码，供展示用）"""
        if not self.config_group:
            return {}
        from core.config import ConfigManager, ConfigRegistry, mask_secret
        items = ConfigRegistry.get_group_items(self.config_group)
        result = {}
        for item in items:
            value = ConfigManager.get(item.key, item.default_value)
            if item.is_secret and isinstance(value, str) and value:
                value = mask_secret(value)
            result[item.key] = value
        return result

    def get_config_items(self) -> List[Dict[str, Any]]:
        """获取实体配置项描述列表（含类型、默认值等元信息；PASSWORD 类型值掩码）"""
        if not self.config_group:
            return []
        from core.config import ConfigManager, ConfigRegistry, mask_secret
        items = ConfigRegistry.get_group_items(self.config_group)
        result = []
        for item in items:
            value = ConfigManager.get(item.key, item.default_value)
            if item.is_secret and isinstance(value, str) and value:
                value = mask_secret(value)
            result.append({
                "key": item.key,
                "description": item.description,
                "value": value,
                "default": item.default_value,
                "type": item.value_type.value if hasattr(item.value_type, 'value') else str(item.value_type),
                "editable": item.editable,
                "required": item.required,
                "enum_options": item.enum_options,
            })
        return result


# ======================================================================
# 参数类型矫正
# ======================================================================


def _coerce_param_value(value: Any, declared: str) -> Any:
    """按 schema 声明类型矫正单个参数值，无法明确转换时返回原值。

    仅做无损明确转换：string←number/bool、integer←数字字符串/整值浮点、
    number←数字字符串、boolean←"true"/"false"/0/1。
    注意 bool 是 int 子类，数值分支需先排除 bool。
    """
    if declared == "string":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        if isinstance(value, (int, float)):
            return str(value)
        return value
    if declared == "integer":
        if isinstance(value, bool):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                return value
        return value
    if declared == "number":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                return value
        return value
    if declared == "boolean":
        if isinstance(value, str):
            lower = value.strip().lower()
            if lower in ("true", "1"):
                return True
            if lower in ("false", "0"):
                return False
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        return value
    return value


def _validate_param_types(params: List[ToolParam], kwargs: Dict[str, Any]) -> str:
    """校验矫正后的参数类型，返回错误描述（空串表示通过）。

    矫正失败的非法值（如 integer 参数收到 "abc"）在此拦截，
    给 AI 清晰可行动的反馈，而非让其在工具内部崩溃成 TypeError。
    """
    if not params or not kwargs:
        return ""
    for param in params:
        if param.adapter is not None and param.name in kwargs:
            try:
                kwargs[param.name] = param.adapter.validate_json(json.dumps(kwargs[param.name]), strict=True)
            except ValidationError as exc:
                errors = exc.errors(include_url=False, include_input=False)
                return "; ".join(
                    f"{param.name}{''.join(f'[{part}]' for part in error['loc'])}: {error['msg']}"
                    for error in errors[:3]
                )
    type_map = {p.name: p.type for p in params if p.adapter is None}
    for key, value in kwargs.items():
        declared = type_map.get(key)
        if declared == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                return f"参数 {key} 需要整数，收到: {value!r}"
        elif declared == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"参数 {key} 需要数字，收到: {value!r}"
        elif declared == "boolean":
            if not isinstance(value, bool):
                return f"参数 {key} 需要布尔值，收到: {value!r}"
    return ""


def _coerce_kwargs_types(params: List[ToolParam], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """按工具 schema 声明类型矫正参数值（LLM 可能传错 JSON 类型）。

    例如纯数字 ID 被按 JSON number 传递、布尔值被按字符串传递时，
    在调用工具函数前统一矫正；schema 未声明的参数原样保留。
    """
    if not params or not kwargs:
        return kwargs
    type_map = {p.name: p.type for p in params}
    coerced: Dict[str, Any] = {}
    for key, value in kwargs.items():
        declared = type_map.get(key)
        if declared is None:
            coerced[key] = value
            continue
        new_value = _coerce_param_value(value, declared)
        if new_value is not value:
            log(
                f"参数类型矫正: {key} ({type(value).__name__} -> {declared})",
                "DEBUG", tag="实体",
            )
        coerced[key] = new_value
    return coerced


def _func_accepts_var_kwargs(func: Callable) -> bool:
    """判断工具函数是否声明了 **kwargs（声明则未知名参属于合法透传）。"""
    try:
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in inspect.signature(func).parameters.values()
        )
    except (TypeError, ValueError):
        return True


def _unwrap_nested_arguments(params: List[ToolParam], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """解开 LLM 偶发的参数嵌套包装（如 {"tool_args": "{\\"image_path\\": ...}"}）。

    部分模型按训练先验把真实参数包进单个包装键（tool_args/arguments 等），
    字符串化后作为唯一参数传入。当没有任何键命中声明参数、且恰好一个
    包装键的值可解析为非空 dict 时，以解包结果为准；与声明参数混传时
    不做猜测，保持原样交由后续校验反馈。
    """
    if not kwargs:
        return kwargs
    declared = {p.name for p in params}
    if any(k in declared for k in kwargs):
        return kwargs
    wrappers = [k for k in kwargs if k != "_timeout"]
    if len(wrappers) != 1:
        return kwargs
    inner: Any = kwargs[wrappers[0]]
    if isinstance(inner, str):
        text = inner.strip()
        if not text.startswith("{"):
            return kwargs
        try:
            inner = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return kwargs
    if isinstance(inner, dict) and inner:
        log(
            f"参数嵌套包装已解包: {wrappers[0]} -> {list(inner)}",
            "WARNING", tag="实体",
        )
        if "_timeout" in kwargs and "_timeout" not in inner:
            inner["_timeout"] = kwargs["_timeout"]
        return inner
    return kwargs


def _resolve_inner_timeout(entity: EntityMetadata, kwargs: Dict[str, Any]) -> float:
    """解析工具 timeout 形参的生效值（AI 传值 > 签名默认值），未声明该形参返回 0。

    自带 timeout 形参的工具（shell/子进程/HTTP 类）在内部自行管理执行超时
    并结构化返回（如整组终止进程），实体层兜底超时须让位于它——否则 AI 按
    工具声明传入更大的 timeout 会被外层 wait_for 提前掐断。
    """
    declared = next(
        (p for p in entity.meta.get("params") or [] if p.name == "timeout"), None,
    )
    if declared is None:
        return 0.0
    value = kwargs.get("timeout", declared.default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


# ======================================================================
# ======================================================================


def _entity_instance_name(instance: Any) -> str:
    """实体实例的注册名（模块.类名_对象id）。"""
    cls = instance.__class__
    return f"{cls.__module__}.{cls.__name__}_{id(instance)}"


class BaseEntity(ABC):  # noqa: B024 — 标记型基类：子类经类属性声明元数据，无需抽象方法
    """实体基类 - 实例化时自动注册到 EntityRegistry"""

    def __init__(self) -> None:
        super().__init__()
        self._registered_apis: List[str] = []
        self._register_instance()

    @catch_exceptions()
    def _register_instance(self) -> None:
        cls = self.__class__
        instance_name = _entity_instance_name(self)

        # 子类可定义 _resolve_config_group() 显式声明配置分组（如频道 adapter/<id>）
        config_group_name = ""
        resolver = getattr(self, "_resolve_config_group", None)
        if callable(resolver):
            try:
                config_group_name = str(resolver() or "")
            except Exception:
                config_group_name = ""

        metadata = EntityMetadata(
            name=instance_name,
            entity_type=getattr(cls, '_entity_type', EntityType.CUSTOM),
            entity_class=cls,
            description=(
                getattr(cls, '_entity_description', '')
                or cls.__doc__
                or f"{cls.__name__}实例"
            ),
            enabled=True,
            instance=self,
            config_group_name=config_group_name,
            meta=dict(getattr(cls, '_entity_meta', {}) or {}),
        )
        EntityRegistry.register(metadata)
        EntityRegistry.activate_entity(instance_name)

    def get_entity_name(self) -> str:
        return _entity_instance_name(self)

    def get_entity_config(self, key: str, default: Any = None) -> Any:
        from core.config import ConfigManager
        return ConfigManager.get(key, default)

    def register_api(self, name: Optional[str] = None, description: str = "") -> Callable[..., Any]:
        """装饰器：将实体方法注册为可发现的 API"""
        @catch_exceptions(reraise=False, tag="entity")
        def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
            api_name = name or f"{self.get_entity_name()}.{method.__name__}"
            self._registered_apis.append(api_name)
            log(f"✅ 实体API注册: {api_name}", "DEBUG")
            return method
        return decorator

    def get_registered_apis(self) -> List[str]:
        return self._registered_apis.copy()


# ======================================================================
# 常量
# ======================================================================

_DEFAULT_TOOL_TIMEOUT = 60.0
# 工具内部 timeout 形参生效值之外，留给收尾（进程组终止/输出落盘）的余量（秒）
_INNER_TIMEOUT_MARGIN = 15.0
_SKIP_ENTITY_METHODS = frozenset({
    'get_entity_name', 'get_entity_config',
    'register_api', 'get_registered_apis',
})
# 未知工具名纠错建议：difflib 相似度阈值与候选数
_SUGGEST_CUTOFF = 0.35
_SUGGEST_MAX = 8
# 日志/事件载荷中的参数与结果预览截断长度
_LOG_RESULT_PREVIEW_LEN = 150
_EVENT_PREVIEW_LEN = 200
_JSON_ERROR_PREVIEW_LEN = 200

# 实体目录中未注册排序权重分组的兜底权重（按字母序排在已注册分组之后）
_UNREGISTERED_GROUP_WEIGHT = 1000

# 配置名单（tool_sleep_groups）强制沉睡分组的通用简介文案
_CONFIG_SLEEP_BRIEF = "低频工具分组，默认沉睡；需要时 activate_tool_group 唤醒"


def _sleep_groups_config_raw() -> str:
    """读取 tool_sleep_groups 原始配置串（空 = 未启用名单）。"""
    from core.config import get_config
    return str(get_config("tool_sleep_groups", "") or "")


def _configured_sleep_groups(config_raw: str) -> set:
    """解析名单配置串为分组集合（逗号分隔，去空白）。"""
    return {g.strip() for g in config_raw.split(",") if g.strip()}


# ======================================================================
# EntityRegistry —— 中央注册枢纽
# ======================================================================


class EntityRegistry:
    """中央实体注册表

    所有模块在初始化时注册为实体，所有能力通过本注册表发现和调用。
    """

    _entities: Dict[str, EntityMetadata] = {}
    _types: Dict[EntityType, List[str]] = {}
    _groups: Dict[str, List[str]] = {}
    _group_descriptions: Dict[str, str] = {}
    _group_modules: Dict[str, str] = {}
    _group_manifests: Dict[str, Dict[str, Any]] = {}
    # 分组排序权重（越小越靠前），经 register_group_order() 注册
    _group_order_weights: Dict[str, int] = {}
    # 跨来源覆盖监听：注册名被不同 source 的工具覆盖时回调 (old, new)，
    # 供 MCP bridge 把被覆盖的工具让位改名保留（重名仲裁：内置保留原名，MCP 加前缀）；
    # 返回 True 表示旧实体已由监听器接管保留，注册表不再发"已覆盖"告警
    _override_hooks: List[
        Callable[["EntityMetadata", "EntityMetadata"], Optional[bool]]
    ] = []

    @classmethod
    def register_override_hook(
        cls, hook: Callable[["EntityMetadata", "EntityMetadata"], Optional[bool]],
    ) -> None:
        """注册跨来源覆盖监听（幂等去重）。

        监听器返回 True 表示旧实体已接管保留（如 MCP 让位改名），
        本次覆盖的结果说明由监听器负责，注册表不重复告警。
        """
        with cls._lock:
            if hook not in cls._override_hooks:
                cls._override_hooks.append(hook)

    @classmethod
    def unregister_override_hook(
        cls, hook: Callable[["EntityMetadata", "EntityMetadata"], Optional[bool]],
    ) -> None:
        """移除跨来源覆盖监听（不存在时静默跳过）。"""
        with cls._lock:
            if hook in cls._override_hooks:
                cls._override_hooks.remove(hook)
    # 工具名候选缓存（未知工具名纠错建议用），注册/注销时失效
    _names_cache: Optional[List[str]] = None
    # 注册表版本号：任何元数据变更（注册/注销/启停/属性覆盖）时递增，
    # 派生缓存（标签索引/实体目录/沉睡分组/工具 schema）随版本递增整体失效
    _version: int = 0
    _tag_index_cache: Optional[Dict[str, List[str]]] = None
    _catalog_cache: Optional[List[Dict[str, Any]]] = None
    _sleepable_cache: Optional[Dict[str, Dict[str, Any]]] = None
    # 沉睡分组缓存对应的名单配置串（tool_sleep_groups）；配置热变更时重算
    _sleepable_cache_config: str = ""
    _schema_cache: Dict[tuple[str, bool], Dict[str, Any]] = {}
    # 注册变更及派生索引的构建共用锁，防止热插拔期间发布旧索引。
    _lock = threading.RLock()

    @classmethod
    def bump_version(cls) -> None:
        """递增注册表版本并使全部派生缓存失效。

        注册表元数据的任何变更（含直接修改 EntityMetadata 属性，如 tags/description
        覆盖）都必须调用本方法，否则按版本缓存的派生数据会过期。
        """
        with cls._lock:
            cls._version += 1
            cls._names_cache = None
            cls._tag_index_cache = None
            cls._catalog_cache = None
            cls._sleepable_cache = None
            cls._sleepable_cache_config = ""
            cls._schema_cache.clear()

    @classmethod
    def version(cls) -> int:
        """当前注册表版本号（供外部做按版本缓存的失效判断）。"""
        return cls._version

    @classmethod
    def catalog_cache_key(cls) -> tuple[int, str]:
        """实体目录和沉睡标记的缓存依据，包含可热更新的沉睡分组名单。"""
        return cls.version(), _sleep_groups_config_raw()

    # ------------------------------------------------------------------
    # 通用注册 / 注销
    # ------------------------------------------------------------------

    @classmethod
    @catch_exceptions(reraise=False, default_value=False, tag="entity")
    def register(cls, metadata: EntityMetadata) -> bool:
        """注册实体"""
        if not metadata.owner:
            origin = getattr(metadata.func or metadata.entity_class, "__module__", "")
            metadata.owner = f"{metadata.source}:{origin}"
        existing = cls._entities.get(metadata.name)
        if existing is not None and existing.owner != metadata.owner:
            if not any(hook(existing, metadata) is True for hook in list(cls._override_hooks)):
                log(f"实体名称冲突，保留原注册: {metadata.name} ({existing.owner} / {metadata.owner})", "ERROR")
                return False
        with cls._lock:
            if cls._entities.get(metadata.name) is not existing:
                log(f"实体注册期间发生并发变更: {metadata.name}", "ERROR")
                return False
            if metadata.name in cls._entities:
                existing = cls._entities[metadata.name]
                if (existing.entity_class and metadata.entity_class
                        and existing.entity_class != metadata.entity_class):
                    log(f"⚠️ 实体名称冲突: {metadata.name}", "WARNING")
                    return False
                cls._remove_from_indexes(metadata.name)

            cls._entities[metadata.name] = metadata
            cls._types.setdefault(metadata.entity_type, []).append(metadata.name)
            if metadata.group:
                cls._groups.setdefault(metadata.group, []).append(metadata.name)
            cls.bump_version()

        def undo() -> None:
            cls.unregister(metadata.name)
            if existing is not None:
                cls.register(existing)

        record_undo(undo, owner=getattr(metadata.func or metadata.entity_class, "__module__", ""))

        log(f"✅ 实体注册: {metadata.name} [{metadata.entity_type.value}]", "DEBUG")
        return True

    @classmethod
    def _remove_from_indexes(cls, name: str) -> None:
        old = cls._entities.get(name)
        if not old:
            return
        if old.entity_type in cls._types:
            try:
                cls._types[old.entity_type].remove(name)
            except ValueError:
                log("_remove_from_indexes 异常已忽略", "DEBUG")
        if old.group and old.group in cls._groups:
            try:
                cls._groups[old.group].remove(name)
            except ValueError:
                log("_remove_from_indexes 异常已忽略", "DEBUG")

    @classmethod
    @catch_exceptions(reraise=False, default_value=False, tag="entity")
    def unregister(cls, name: str) -> bool:
        """注销实体"""
        with cls._lock:
            if name not in cls._entities:
                return False
            metadata = cls._entities[name]
            if metadata.instance:
                cls.deactivate_entity(name)
            cls._remove_from_indexes(name)
            del cls._entities[name]
            cls.bump_version()
        log(f"✅ 实体注销: {name}", "DEBUG")
        return True

    # ------------------------------------------------------------------
    # 便捷注册方法
    # ------------------------------------------------------------------

    @classmethod
    def register_tool(
        cls,
        name: str,
        func: Callable,
        description: str = "",
        group: str = "default",
        params: Optional[List[ToolParam]] = None,
        tags: Optional[List[str]] = None,
        source: str = "internal",
        cacheable: bool = False,
        meta: Optional[Dict[str, Any]] = None,
        check_fn: Optional[Callable] = None,
        allow_sleep: bool = False,
        sleep_brief: str = "",
        owner: str = "",
        catalog_brief: str = "",
    ) -> bool:
        """注册工具实体。

        Args:
            check_fn: 工具门控前置检查（零参数 callable，返回 bool 或 Awaitable[bool]），
                检查不通过时工具不出现在 LLM schema 中。
            allow_sleep: 是否允许沉睡（沉睡时仅展示 sleep_brief，激活后恢复完整 schema）。
            sleep_brief: 沉睡状态下展示给 AI 的简短描述。
            catalog_brief: 在分组目录中展示的功能短句，留空则省略。
        """
        tool_meta: Dict[str, Any] = {"params": params or []}
        if meta:
            tool_meta.update(meta)
        if check_fn is not None:
            tool_meta["check_fn"] = check_fn
        if allow_sleep:
            tool_meta["allow_sleep"] = True
        if sleep_brief:
            tool_meta["sleep_brief"] = sleep_brief

        return cls.register(EntityMetadata(
            name=name,
            entity_type=EntityType.TOOL,
            description=description or name,
            enabled=True,
            group=group,
            source=source,
            owner=owner,
            tags=tags or [],
            func=func,
            is_async=inspect.iscoroutinefunction(func),
            meta=tool_meta,
            catalog_brief=" ".join(catalog_brief.split()),
        ))

    @classmethod
    def register_group(cls, group: str, description: str) -> None:
        """注册实体分组描述，供 AI 进行实体目录发现。"""
        record_mapping(cls._group_modules, group)
        cls._group_modules[group] = caller_module()
        previous = cls._group_descriptions.get(group)
        def undo() -> None:
            if previous is None:
                cls._group_descriptions.pop(group, None)
            else:
                cls._group_descriptions[group] = previous
            cls.bump_version()
        record_undo(undo)
        cls._group_descriptions[group] = description
        cls.bump_version()
        log(f"✅ 实体分组注册: {group}", "DEBUG")

    @classmethod
    def register_group_manifest(cls, group: str, manifest: Dict[str, Any]) -> None:
        """注册实体分组展示清单（display_name / icon / description / version）。"""
        previous = cls._group_manifests.get(group)
        def undo() -> None:
            if previous is None:
                cls._group_manifests.pop(group, None)
            else:
                cls._group_manifests[group] = previous
            cls.bump_version()
        record_undo(undo)
        cls._group_manifests[group] = manifest
        cls.bump_version()

    @classmethod
    def get_group_manifest(cls, group: str) -> Dict[str, Any]:
        """获取分组展示清单，未注册时返回空字典。"""
        return cls._group_manifests.get(group, {})

    @classmethod
    def get_group_description(cls, group: str) -> str:
        """获取分组描述"""
        return cls._group_descriptions.get(group, "")

    @classmethod
    def get_group_module(cls, group: str) -> str:
        """返回分组声明的定义模块，供装卸载判定归属。"""
        return cls._group_modules.get(group, "")

    @classmethod
    def list_groups(cls) -> List[str]:
        """返回所有已注册的分组名。"""
        return list(cls._groups.keys())

    @classmethod
    def list_declared_groups(cls) -> List[str]:
        """返回所有已声明描述的分组名（含尚无实体的分组，热插拔差集记录用）。"""
        return list(cls._group_descriptions.keys())

    @classmethod
    def list_group_tools(cls, group: str) -> List[str]:
        """返回分组内现存的工具实体名（热拔除时判断分组是否已被腾空）。"""
        return [e.name for e in cls.get_by_group(group) if e.entity_type == EntityType.TOOL]

    @classmethod
    def register_group_order(cls, group: str, weight: int) -> None:
        """注册分组在实体目录中的排序权重（越小越靠前）。

        业务模块注册工具分组时可调用本方法覆盖默认顺序；
        未注册权重的分组按字母序排在末尾。
        """
        previous = cls._group_order_weights.get(group)
        def undo() -> None:
            if previous is None:
                cls._group_order_weights.pop(group, None)
            else:
                cls._group_order_weights[group] = previous
            cls.bump_version()
        record_undo(undo)
        cls._group_order_weights[group] = weight
        cls.bump_version()

    @classmethod
    def group_sort_key(cls, group: str) -> tuple:
        """分组排序键（权重, 组名）：未注册权重的分组按字母序排在末尾。"""
        return (cls._group_order_weights.get(group, _UNREGISTERED_GROUP_WEIGHT), group)

    @classmethod
    def get_entity_catalog(cls) -> List[Dict[str, Any]]:
        """生成实体目录（两级发现的第一级）。

        返回分组名、描述、工具数量及已启用工具选填的功能短句。
        具体工具通过 list_entity_methods 按需查询。
        分组按 register_group_order() 注册的权重排列，未注册分组按字母序排尾。
        结果按注册表版本缓存，返回拷贝供调用方安全使用。
        """
        with cls._lock:
            if cls._catalog_cache is None:
                cls._catalog_cache = cls._build_entity_catalog()
            catalog = cls._catalog_cache
        return [dict(entry) for entry in catalog]

    @classmethod
    def _build_entity_catalog(cls) -> List[Dict[str, Any]]:
        """在注册表锁内汇总已启用工具的分组和简介。"""
        catalog: List[Dict[str, Any]] = []
        for group in cls._groups:
            tools = [e for e in cls.get_by_group(group) if e.entity_type == EntityType.TOOL and e.enabled]
            if not tools:
                continue
            entry: Dict[str, Any] = {
                "group": group,
                "description": cls._group_descriptions.get(group, ""),
                "tool_count": len(tools),
                "manifest": cls._group_manifests.get(group, {}),
            }
            briefs = tuple(sorted({e.catalog_brief for e in tools if e.catalog_brief}))
            if briefs:
                entry["tool_briefs"] = briefs
            catalog.append(entry)

        def _sort_key(entry: Dict[str, Any]) -> tuple:
            return cls.group_sort_key(entry["group"])

        catalog.sort(key=_sort_key)
        return catalog

    @classmethod
    def import_from_api_registry(cls) -> int:
        """从 APIRegistry 批量导入 PUBLIC API 作为工具实体。

        兼容旧版 APIRegistry 双轨注册的过渡入口；
        PUBLIC API 应直接通过 EntityRegistry.register_tool() 注册。
        """
        try:
            from core.api import APIRegistry, ApiScope
        except ImportError:
            return 0

        count = 0
        for api_meta in APIRegistry.get_by_scope(ApiScope.PUBLIC):
            if not api_meta.enabled or cls.exists(api_meta.name):
                continue
            params: List[ToolParam] = [
                ToolParam(
                    name=p.name,
                    type=_python_type_to_json_type(p.param_type),
                    required=p.required,
                    default=p.default_value,
                )
                for p in api_meta.parameters
            ]
            cls.register_tool(
                name=api_meta.name,
                func=api_meta.func,
                description=api_meta.description,
                group=api_meta.group,
                params=params,
                tags=api_meta.tags,
                source="api_registry",
            )
            count += 1
        if count:
            log(f"从 APIRegistry 导入 {count} 个工具实体")
        return count

    # ------------------------------------------------------------------
    # 查询方法
    # ------------------------------------------------------------------

    @classmethod
    def get(cls, name: str) -> Optional[EntityMetadata]:
        return cls._entities.get(name)

    @classmethod
    def get_instance(cls, name: str) -> Optional[Any]:
        metadata = cls._entities.get(name)
        if metadata and metadata.enabled and metadata.instance:
            return metadata.instance
        return None

    @classmethod
    def get_by_type(cls, entity_type: EntityType) -> List[EntityMetadata]:
        with cls._lock:
            return [cls._entities[n] for n in cls._types.get(entity_type, []) if n in cls._entities]

    @classmethod
    def get_by_group(cls, group: str) -> List[EntityMetadata]:
        with cls._lock:
            return [cls._entities[n] for n in cls._groups.get(group, []) if n in cls._entities]

    @classmethod
    def get_all(cls) -> List[EntityMetadata]:
        with cls._lock:
            return list(cls._entities.values())

    @classmethod
    def get_all_names(cls) -> List[str]:
        return list(cls._entities.keys())

    @classmethod
    def _get_all_names_cached(cls) -> List[str]:
        """实体名候选列表（带缓存，供未知工具名纠错建议复用）。"""
        with cls._lock:
            if cls._names_cache is None:
                cls._names_cache = list(cls._entities.keys())
            return cls._names_cache

    @classmethod
    def exists(cls, name: str) -> bool:
        return name in cls._entities

    @classmethod
    def search(cls, keyword: str) -> List[EntityMetadata]:
        """按关键词搜索实体名称、描述、目录短句、分组与标签。"""
        kw = keyword.lower()
        return [
            e for e in cls.get_all()
            if (kw in e.name.lower()
                or kw in e.description.lower()
                or kw in e.catalog_brief.lower()
                or kw in e.group.lower()
                or kw in cls.get_group_description(e.group).lower()
                or any(kw in t.lower() for t in e.tags))
        ]

    @classmethod
    def _tag_index(cls) -> Dict[str, List[str]]:
        """tag（小写）-> 实体名列表 索引（按注册表版本缓存，变更时整体重建）。"""
        with cls._lock:
            if cls._tag_index_cache is None:
                index: Dict[str, List[str]] = {}
                for name, e in cls._entities.items():
                    for t in e.tags:
                        index.setdefault(t.lower(), []).append(name)
                cls._tag_index_cache = index
            return cls._tag_index_cache

    @classmethod
    def get_by_tag(cls, tag: str) -> List[EntityMetadata]:
        """按标签精确匹配查询实体。"""
        with cls._lock:
            return [cls._entities[n] for n in cls._tag_index().get(tag.lower(), []) if n in cls._entities]

    # ------------------------------------------------------------------
    # 工具系统方法
    # ------------------------------------------------------------------

    @classmethod
    def get_tool_schemas(cls, *, enabled_only: bool = True) -> List[Dict[str, Any]]:
        """生成所有 TOOL 实体的 OpenAI function-calling schema"""
        return [
            cls._get_tool_schema(e)
            for e in cls.get_by_type(EntityType.TOOL)
            if not enabled_only or e.enabled
        ]

    @classmethod
    def get_tool_schema_by_names(cls, names: List[str], *, group: Optional[str] = None) -> List[Dict[str, Any]]:
        """按精确名称获取已启用工具的 schema，可限定所属分组。"""
        return [
            cls._get_tool_schema(e)
            for n in names
            if (e := cls.get(n)) and e.entity_type == EntityType.TOOL and e.enabled
            and (group is None or e.group == group)
        ]

    @classmethod
    def get_tool_schemas_by_group(cls, group: str) -> List[Dict[str, Any]]:
        """按分组构建工具 schema"""
        return [
            cls._get_tool_schema(e)
            for e in cls.get_by_group(group)
            if e.entity_type == EntityType.TOOL and e.enabled
        ]

    @classmethod
    def get_tool_schema_by_tags(cls, tags: List[str]) -> List[Dict[str, Any]]:
        """返回包含任一指定 tag 的已启用工具的 schema。"""
        with cls._lock:
            index = cls._tag_index()
            names = dict.fromkeys(name for tag in tags for name in index.get(tag.lower(), []))
            return [
                cls._get_tool_schema(e)
                for name in names
                if (e := cls.get(name)) and e.entity_type == EntityType.TOOL and e.enabled and e.func
            ]

    @classmethod
    async def get_active_tools(cls, names: List[str]) -> List[EntityMetadata]:
        """按名称返回通过门控检查的工具实体（check_fn 不通过的被过滤）。

        门控结果带 TTL 缓存（见 core.tool_gate.ToolGate），
        门控总开关关闭时不过滤直接返回。
        """
        entities = [
            e for n in names
            if (e := cls.get(n)) and e.entity_type == EntityType.TOOL and e.enabled and e.func
        ]
        try:
            from core.tool_gate import is_gate_enabled, tool_gate
        except ImportError:
            return entities
        if not is_gate_enabled():
            return entities
        verdicts = await tool_gate.filter_names({e.name: e.check_fn for e in entities})
        filtered = [e for e in entities if verdicts.get(e.name, True)]
        blocked = [e.name for e in entities if not verdicts.get(e.name, True)]
        if blocked:
            log(f"工具门控过滤: {', '.join(blocked)} (check_fn 未通过)", "DEBUG", tag="门控")
        return filtered

    @classmethod
    async def get_active_tool_schema_by_names(cls, names: List[str], *, native: bool = False) -> List[Dict[str, Any]]:
        """按名称和门控取定义。模型原生目录保留常驻工具说明，其他方法只带签名。"""
        return [
            cls._get_tool_schema(entity, signature_only=native and "always" not in entity.tags)
            for entity in await cls.get_active_tools(names)
        ]

    @classmethod
    def get_sleepable_groups(cls, config_raw: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """返回可沉睡的工具分组信息 {group: {"brief": ..., "tool_count": ...}}。

        分组内任一工具声明 allow_sleep=True 且带 sleep_brief 时，
        该分组视为可沉睡分组，沉睡期间以 brief 代替完整 schema 展示；
        配置名单 tool_sleep_groups 内的分组同样视为可沉睡（always 标签
        工具除外），brief 取通用文案。结果按注册表版本 + 名单配置串缓存，
        返回拷贝供调用方安全使用。提示词渲染可传入已读取的配置串。
        """
        if config_raw is None:
            config_raw = _sleep_groups_config_raw()
        with cls._lock:
            if cls._sleepable_cache is None or cls._sleepable_cache_config != config_raw:
                config_groups = _configured_sleep_groups(config_raw)
                result: Dict[str, Dict[str, Any]] = {}
                for _, e in sorted(cls._entities.items()):
                    if e.entity_type != EntityType.TOOL or not e.enabled or not e.func:
                        continue
                    if not cls.is_sleepable(e, config_groups):
                        continue
                    entry = result.setdefault(e.group, {"tool_count": 0})
                    entry["tool_count"] += 1
                    if e.allow_sleep and e.sleep_brief:
                        entry.setdefault("brief", e.sleep_brief)
                for entry in result.values():
                    entry.setdefault("brief", _CONFIG_SLEEP_BRIEF)
                cls._sleepable_cache = result
                cls._sleepable_cache_config = config_raw
            return {g: dict(info) for g, info in cls._sleepable_cache.items()}

    @classmethod
    def is_sleepable(cls, entity: EntityMetadata, config_groups: Optional[set] = None) -> bool:
        """工具是否属于可沉睡分组（沉睡过滤与目录展示的单一判定源）。

        代码声明 allow_sleep 优先；配置名单 tool_sleep_groups 强制沉睡的
        分组中，always 标签工具豁免——回复必需工具不能被配置误沉睡。
        config_groups 传入预解析名单（热路径复用，缺省自行读取配置）。
        """
        if entity.allow_sleep and entity.sleep_brief:
            return True
        if "always" in entity.tags:
            return False
        groups = config_groups if config_groups is not None else _configured_sleep_groups(
            _sleep_groups_config_raw())
        return entity.group in groups

    @classmethod
    def _get_tool_schema(cls, entity: EntityMetadata, *, signature_only: bool = False) -> Dict[str, Any]:
        """缓存同一注册定义的完整文档和原生签名，注册表版本变更时整体失效。

        返回值为缓存共享对象，调用方只读使用，禁止原地修改。
        """
        with cls._lock:
            key = (entity.name, signature_only)
            registered = cls._entities.get(entity.name) is entity
            if registered and (cached := cls._schema_cache.get(key)) is not None:
                return cached
            if signature_only:
                from core.tool_schema import native_tool_signature
                schema = native_tool_signature(cls._get_tool_schema(entity))
            else:
                schema = cls._build_tool_schema(entity)
            if registered:
                cls._schema_cache[key] = schema
            return schema

    @staticmethod
    def _build_tool_schema(entity: EntityMetadata) -> Dict[str, Any]:
        """单个 TOOL 实体 -> OpenAI function schema"""
        properties: Dict[str, Any] = {}
        required: List[str] = []
        definitions: Dict[str, Any] = {}

        for p in entity.meta.get("params", []):
            prop: Dict[str, Any] = {"type": p.type} if p.type else {}
            if p.description:
                prop["description"] = p.description
            if p.enum:
                prop["enum"] = p.enum
            if p.schema_extra:
                if "anyOf" in p.schema_extra or "$ref" in p.schema_extra:
                    prop.pop("type", None)
                prop.update(p.schema_extra)
            definitions.update(prop.pop("$defs", {}))
            properties[p.name] = prop
            if p.required:
                required.append(p.name)

        # AI 可动态指定超时时间
        properties["_timeout"] = {
            "type": "number",
            "description": "执行超时时间（秒），不传则使用默认值",
        }

        params_schema: Dict[str, Any] = {"type": "object", "properties": properties}
        if definitions:
            params_schema["$defs"] = definitions
        if required:
            params_schema["required"] = required

        return {
            "type": "function",
            "function": {
                "name": entity.name,
                "description": entity.description or entity.name,
                "parameters": params_schema,
            },
        }

    @classmethod
    async def execute_tool(
        cls, name: str, arguments: str = "", *, timeout: float = _DEFAULT_TOOL_TIMEOUT,
    ) -> str:
        """执行工具并关联请求、调用与结果；失败诊断只附加到工具链尾部。"""
        from core.tool_context import request_trace

        call_id = uuid.uuid4().hex
        trace = request_trace()
        entity = cls.get(name)
        sensitive_result = entity is not None and entity.meta.get("sensitive_result") is True
        identity = {"request": trace, "call_id": call_id, "name": name}
        labels = tag_label("call_id", call_id) + tag_label("tool", name)
        if trace.get("request_id"):
            labels += tag_label("request_id", trace["request_id"])
        observation = ExecutionObservation()
        await event_bus.emit(EVENT_TRACE_CALL_START, {
            **identity, "group": entity.group if entity else "",
            "entity_type": entity.entity_type.value if entity else "tool",
            "arguments_preview": sanitize_text(arguments)[:_EVENT_PREVIEW_LEN],
        })
        log(f"▶ 执行工具 {labels}", "DEBUG", tag="实体")
        try:
            result = await cls._invoke_tool(name, arguments, timeout=timeout)
        except asyncio.CancelledError as exc:
            receipt = sanitize_text(exc.result) if isinstance(exc, ToolCancelled) else ""
            await event_bus.emit(EVENT_TRACE_CALL_END, {
                **identity, "duration_ms": round(observation.elapsed_ms),
                "success": False, "error": extract_error_text(receipt) if receipt else "工具调用已取消，执行结果未确认",
                "cancelled": True,
                "result_preview": receipt[:_EVENT_PREVIEW_LEN],
            })
            raise
        except Exception as exc:
            result = error_from_exception(exc, action=f"工具 {name} 执行",
                                          retry_safe=bool(entity and entity.meta.get("concurrency_safe")))
        error = extract_error_text(result)
        if error:
            payload = parse_tool_result_json(result)
            if isinstance(payload, dict):
                payload["diagnostic"] = {"tool": name, "call_id": call_id, **trace}
                result = sanitize_text(json.dumps(payload, ensure_ascii=False))
                error = extract_error_text(result)
        duration = round(observation.elapsed_ms)
        observed_result = redact_tool_result(result, sensitive_result=sensitive_result)
        await event_bus.emit(EVENT_TRACE_CALL_END, {
            **identity, "duration_ms": duration, "success": not bool(error),
            "error": error, "result_preview": observed_result[:_EVENT_PREVIEW_LEN],
        })
        log(f"◀ 工具{'失败' if error else '完成'} {labels}: {observed_result[:_LOG_RESULT_PREVIEW_LEN]}",
            "WARNING" if error else "DEBUG", tag="实体")
        return result

    @classmethod
    async def _invoke_tool(
        cls,
        name: str,
        arguments: str = "",
        *,
        timeout: float = _DEFAULT_TOOL_TIMEOUT,
    ) -> str:
        """校验工具参数并在声明的预算内执行。"""
        entity = cls.get(name)
        if entity is None:
            catalog = cls.get_entity_catalog()
            groups = [
                f"{e['group']}({e['tool_count']}个方法)"
                for e in catalog
            ]
            all_tool_names = cls._get_all_names_cached()
            suggested = difflib.get_close_matches(
                name, all_tool_names, n=_SUGGEST_MAX, cutoff=_SUGGEST_CUTOFF,
            )
            return tool_error(
                f"工具 '{name}' 不存在或当前不可用，请勿猜测工具名。",
                cause=ErrorCause.NOT_FOUND, retryable=False, code="TOOL_NOT_FOUND",
                hint='先用 list_entity_methods 查询分组的方法与参数；检查工具门控、沉睡与启用状态。',
                available_groups=groups, suggested_tools=suggested,
            )
        if not entity.enabled:
            return tool_error(f"工具已禁用: {name}", cause=ErrorCause.STATE, retryable=False, code="TOOL_DISABLED", hint="该工具未执行；检查工具启用状态")
        if entity.func is None:
            return tool_error(f"工具无执行函数: {name}", cause=ErrorCause.STATE, retryable=False, code="TOOL_UNAVAILABLE", hint="检查模块是否已完成注册")

        try:
            repaired = repair_json_arguments(arguments) if arguments else "{}"
            kwargs = json.loads(repaired) if arguments else {}
        except json.JSONDecodeError as e:
            preview = arguments[:_JSON_ERROR_PREVIEW_LEN] if arguments else ""
            return tool_error(f"参数 JSON 解析失败: {e}", cause=ErrorCause.PARAM,
                              retryable=False, code="TOOL_ARGUMENTS_INVALID", args_preview=preview,
                              hint="按工具 schema 提供 JSON 对象")
        if not isinstance(kwargs, dict):
            return tool_error("工具参数必须是 JSON 对象", cause=ErrorCause.PARAM,
                              retryable=False, code="TOOL_ARGUMENTS_INVALID",
                              hint="使用参数名作为键；无参数时传 {}")

        # 按 schema 声明类型矫正参数（LLM 可能传错 JSON 类型，如数字 ID 按 number 传递）
        if isinstance(kwargs, dict):
            # 解开模型先验产生的嵌套包装（{"tool_args": "{...}"}）
            kwargs = _unwrap_nested_arguments(entity.meta.get("params") or [], kwargs)
            kwargs = _coerce_kwargs_types(entity.meta.get("params") or [], kwargs)
            # 矫正失败的非法值在此拦截，给 AI 清晰反馈而非工具内部 TypeError
            type_error = _validate_param_types(entity.meta.get("params") or [], kwargs)
            if type_error:
                return tool_error(f"参数类型错误: {type_error}", cause=ErrorCause.PARAM,
                                  retryable=False, code="TOOL_ARGUMENTS_INVALID",
                                  hint="请按工具 schema 声明的类型传参后重试")
            # schema 未声明的参数对不接收 **kwargs 的工具必然崩溃成 TypeError，
            # 提前拦截并返回正确参数列表，避免 AI 盲猜参数名反复失败
            if not _func_accepts_var_kwargs(entity.func):
                declared = {p.name for p in entity.meta.get("params") or []}
                declared.add("_timeout")
                unknown = sorted(k for k in kwargs if k not in declared)
                if unknown:
                    log(
                        f"工具参数拦截: {name} 收到未知参数 {unknown}",
                        "WARNING", tag="实体",
                    )
                    return tool_error(f"参数错误: 工具 {name} 不接受参数 {unknown}",
                                      cause=ErrorCause.PARAM, retryable=False, code="TOOL_ARGUMENTS_INVALID",
                                      valid_params=sorted(declared - {"_timeout"}),
                                      hint="请仅使用 valid_params 列出的参数名修正后重试")

        # 优先级: AI 传入 > 装饰器定义 > 全局默认
        ai_timeout = kwargs.pop("_timeout", None)
        meta_timeout = entity.meta.get("timeout") if entity.meta else None

        try:
            signature = inspect.signature(entity.func)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            try:
                signature.bind(**kwargs)
            except TypeError as exc:
                return tool_error(f"工具参数不完整或不匹配: {exc}", cause=ErrorCause.PARAM,
                                  retryable=False, code="TOOL_ARGUMENTS_INVALID",
                                  hint="按工具 schema 补齐必填参数并检查参数名")

        if ai_timeout is not None and (isinstance(ai_timeout, bool) or not isinstance(ai_timeout, (int, float))
                                       or not math.isfinite(ai_timeout) or ai_timeout <= 0):
            return tool_error("_timeout 必须为有限正数（秒）", cause=ErrorCause.PARAM,
                              retryable=False, code="TOOL_ARGUMENTS_INVALID")
        if ai_timeout is not None:
            tool_timeout = float(ai_timeout)
        elif meta_timeout is not None:
            tool_timeout = float(meta_timeout)
        else:
            tool_timeout = timeout

        # 工具自带 timeout 形参时，以其生效值 + 收尾余量为兜底下限：
        # 超时的判定与终止交由工具自身的超时管理，决定权在 AI 传参
        inner_timeout = _resolve_inner_timeout(entity, kwargs)
        if inner_timeout > 0:
            tool_timeout = max(tool_timeout, inner_timeout + _INNER_TIMEOUT_MARGIN)

        # 声明 timeout=0 的工具自行管理动态请求预算；显式 _timeout 仍保持最高优先级。
        deadline = asyncio.timeout(tool_timeout if tool_timeout else None)
        deadline_token = current_tool_deadline.set(monotonic() + tool_timeout if tool_timeout else None)
        try:
            from core.tool_preconditions import tool_precondition_port
            if tool_precondition_port.bound:
                blocked = tool_precondition_port.get()(name)
                if blocked is not None:
                    return blocked
            signal = get_execution_signal()
            if signal is not None:
                signal.checkpoint()
            if entity.is_async:
                coro = entity.func(**kwargs)
            else:
                coro = _run_sync_tool(name, entity.func, kwargs)
            async with deadline:
                return _serialize_result(await coro)
        except asyncio.CancelledError as exc:
            if deadline.expired() and isinstance(exc, ToolCancelled):
                receipt = parse_tool_result_json(exc.result)
                if isinstance(receipt, dict):
                    receipt.update(cause=ErrorCause.TIMEOUT, retryable=False, timeout_seconds=tool_timeout,
                                   error=f"工具执行超时 ({tool_timeout}s)，资源已收束；请核对部分完成回执")
                    return json.dumps(receipt, ensure_ascii=False)
            raise
        except asyncio.TimeoutError:
            return tool_error(
                f"工具执行超时 ({tool_timeout}s): {name}", cause=ErrorCause.TIMEOUT,
                retryable=False, code="TOOL_TIMEOUT", outcome="unknown",
                hint="先检查操作状态或产物，再决定是否重试；超时不代表操作未生效",
                timeout_seconds=tool_timeout, background_may_continue=not entity.is_async,
            )
        finally:
            current_tool_deadline.reset(deadline_token)

    @classmethod
    async def execute_tool_call(cls, tool_call: Any) -> str:
        """执行 LLM 返回的 ToolCall（duck-typed: 需有 .name 和 .arguments）"""
        return await cls.execute_tool(tool_call.name, tool_call.arguments or "")

    # ------------------------------------------------------------------
    # 状态管理
    # ------------------------------------------------------------------

    @classmethod
    def enable(cls, name: str) -> bool:
        with cls._lock:
            if name in cls._entities:
                if not cls._entities[name].enabled:
                    cls._entities[name].enabled = True
                    cls.bump_version()
                log(f"✅ 实体已启用: {name}", "DEBUG")
                return True
            return False

    @classmethod
    def disable(cls, name: str) -> bool:
        with cls._lock:
            if name in cls._entities:
                if cls._entities[name].enabled:
                    cls._entities[name].enabled = False
                    cls.bump_version()
                log(f"⚠️ 实体已禁用: {name}", "DEBUG")
                return True
            return False

    @classmethod
    def enable_group(cls, group: str) -> int:
        """启用分组内全部实体，返回受影响的实体数。"""
        with cls._lock:
            names = cls._groups.get(group, [])
            count = 0
            for n in names:
                if n in cls._entities and not cls._entities[n].enabled:
                    cls._entities[n].enabled = True
                    count += 1
            if count:
                cls.bump_version()
                log(f"✅ 分组已启用: {group} ({count} 个实体)", "DEBUG")
            return count

    @classmethod
    def disable_group(cls, group: str) -> int:
        """禁用分组内全部实体，返回受影响的实体数。"""
        with cls._lock:
            names = cls._groups.get(group, [])
            count = 0
            for n in names:
                if n in cls._entities and cls._entities[n].enabled:
                    cls._entities[n].enabled = False
                    count += 1
            if count:
                cls.bump_version()
                log(f"⚠️ 分组已禁用: {group} ({count} 个实体)", "DEBUG")
            return count

    @classmethod
    def unregister_group(cls, group: str) -> int:
        """注销分组内全部实体并清理分组元数据，返回移除的实体数。

        展示清单（manifest）与排序权重随分组一并清除（热插拔回收后不留残留）。
        """
        with cls._lock:
            names = list(cls._groups.get(group, []))
            count = 0
            for n in names:
                if cls.unregister(n):
                    count += 1
            cls._groups.pop(group, None)
            cls._group_descriptions.pop(group, None)
            cls._group_modules.pop(group, None)
            cls._group_manifests.pop(group, None)
            cls._group_order_weights.pop(group, None)
            cls._catalog_cache = None
            if count:
                log(f"🧹 分组已注销: {group} ({count} 个实体)", "DEBUG")
            return count

    @classmethod
    def is_group_enabled(cls, group: str) -> bool:
        """分组内所有 TOOL 实体是否均已启用。"""
        tools = [e for e in cls.get_by_group(group) if e.entity_type == EntityType.TOOL]
        return bool(tools) and all(t.enabled for t in tools)

    @classmethod
    def group_has_enabled_tools(cls, group: str) -> bool:
        """分组内是否存在任一启用的 TOOL 实体（与实体目录的分组可见性同口径）。"""
        return any(e.entity_type == EntityType.TOOL and e.enabled for e in cls.get_by_group(group))

    @classmethod
    def set_enabled(cls, name: str, enabled: bool, *, persist: bool = True) -> bool:
        """设置实体启用状态，返回实体是否存在。

        persist=True（默认，用户显式开关）同步写入 entity_states 持久化，
        重启后由 state_restore 回放；回放与派生状态路径（频道接口开关）
        传 persist=False 仅改内存态。
        """
        ok = cls.enable(name) if enabled else cls.disable(name)
        if ok and persist:
            cls._persist_entity_states({name: enabled})
        return ok

    @classmethod
    def set_group_enabled(cls, group: str, enabled: bool, *, persist: bool = True) -> int:
        """设置分组内全部实体的启用状态，返回受影响的实体数。

        持久化口径：分组内全部 TOOL 实体（含无分组的 default 桶），
        与启动回放 apply_entity_states 的逐实体格式对齐。
        """
        count = cls.enable_group(group) if enabled else cls.disable_group(group)
        if persist:
            updates = {
                e.name: enabled
                for e in cls._entities.values()
                if e.entity_type == EntityType.TOOL and (e.group or "default") == group
            }
            if updates:
                cls._persist_entity_states(updates)
        return count

    @classmethod
    def _persist_entity_states(cls, updates: Dict[str, bool]) -> None:
        """把启用状态合并写入 entity_states 并落盘（启停持久化的唯一实现）。"""
        from core.config import ConfigManager

        states = ConfigManager.get("entity_states", {})
        if not isinstance(states, dict):
            states = {}
        states.update(updates)
        ConfigManager.set("entity_states", states)
        ConfigManager.save()

    @classmethod
    @catch_exceptions(reraise=False, default_value=False, tag="entity")
    def activate_entity(cls, name: str) -> bool:
        """激活实体并注册其公共方法为 API（仅 BaseEntity 实例）"""
        metadata = cls.get(name)
        if not metadata or not metadata.instance:
            log(f"❌ 实体不存在或无实例: {name}", "ERROR")
            return False

        metadata.enabled = True
        cls.bump_version()
        entity_type = getattr(
            metadata.entity_class, '_entity_type', EntityType.CUSTOM,
        ).value
        entity_name = metadata.entity_class.__name__  # type: ignore[union-attr]
        api_group = f"{entity_type}/{entity_name}"
        cls._auto_register_entity_apis(metadata, api_group)
        log(f"✅ 实体已激活: {name}")
        return True

    @classmethod
    @catch_exceptions(reraise=False, default_value=False, tag="entity")
    def deactivate_entity(cls, name: str) -> bool:
        """失活实体并清理其已注册 API 跟踪记录"""
        metadata = cls.get(name)
        if not metadata:
            return False

        metadata.enabled = False
        cls.bump_version()
        if metadata.instance and hasattr(metadata.instance, '_registered_apis'):
            metadata.instance._registered_apis.clear()

        log(f"✅ 实体已失活: {name}")
        return True

    @classmethod
    @catch_exceptions(reraise=False, tag="entity")
    def _auto_register_entity_apis(
        cls, metadata: EntityMetadata, api_group: str,
    ) -> None:
        instance = metadata.instance
        if not instance:
            return
        for method_name, member in inspect.getmembers_static(instance):
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            if (not method_name.startswith('_')
                    and callable(member)
                    and method_name not in _SKIP_ENTITY_METHODS):
                api_name = f"{metadata.name}.{method_name}"
                if hasattr(instance, '_registered_apis'):
                    if api_name not in instance._registered_apis:
                        instance._registered_apis.append(api_name)

    # ------------------------------------------------------------------
    # 清理 / 统计
    # ------------------------------------------------------------------

    @classmethod
    def clear(cls) -> None:
        """清空所有实体"""
        with cls._lock:
            for name in list(cls._entities.keys()):
                metadata = cls._entities.get(name)
                if metadata and metadata.instance:
                    cls.deactivate_entity(name)
            cls._entities.clear()
            cls._types.clear()
            cls._groups.clear()
            cls._group_descriptions.clear()
            cls._group_modules.clear()
            cls._group_manifests.clear()
            cls.bump_version()
            log("🧹 实体注册表已清空")

    @classmethod
    def get_statistics(cls) -> Dict[str, Any]:
        """获取统计摘要"""
        with cls._lock:
            return {
                'total_entities': len(cls._entities),
                'enabled_entities': sum(1 for e in cls._entities.values() if e.enabled),
                'types': {
                    t.value: len(names)
                    for t, names in cls._types.items() if names
                },
                'groups': {
                    g: len(names)
                    for g, names in cls._groups.items() if names
                },
            }

    @classmethod
    def get_summary(cls) -> Dict[str, Any]:
        """生成实体概览（供 AI query_entities 工具使用）"""
        with cls._lock:
            summary: Dict[str, Any] = {
                "total": len(cls._entities),
                "enabled": sum(1 for e in cls._entities.values() if e.enabled),
                "types": {},
            }
            for etype in EntityType:
                entities = cls.get_by_type(etype)
                if not entities:
                    continue
                summary["types"][etype.value] = {
                    "count": len(entities),
                    "enabled": sum(1 for e in entities if e.enabled),
                    "items": [
                        {
                            "name": e.name,
                            "description": e.description,
                            "enabled": e.enabled,
                            "group": e.group,
                            "config_group": e.config_group,
                        }
                        for e in entities
                    ],
                }
            return summary


# ======================================================================
# Helpers
# ======================================================================

_PYTHON_TYPE_MAP = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "list": "array",
    "dict": "object",
}


def _python_type_to_json_type(py_type: str) -> str:
    low = py_type.lower().strip()
    # 去掉 repr 风格的包装（如 "<class 'str'>" -> "str"）
    if low.startswith("<class") and low.endswith(">"):
        low = low[len("<class"):-1].strip().strip("'\"")
    low = low.strip("<>\"'").strip()
    # 先精确匹配（如 "str"、"list"）
    if low in _PYTHON_TYPE_MAP:
        return _PYTHON_TYPE_MAP[low]
    # 子串匹配时容器类型优先（"List[str]" 应映射 array 而非 string）
    for container in ("list", "dict"):
        if container in low:
            return _PYTHON_TYPE_MAP[container]
    for k, v in _PYTHON_TYPE_MAP.items():
        if k in low:
            return v
    return "string"


def _serialize_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)
