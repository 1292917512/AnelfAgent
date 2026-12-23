"""协议适配器共享类型、工具与注册表。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Generic, List, Optional, Protocol, Tuple, TypeVar
from urllib.parse import urlparse

from core.log import log
from core.registration import belongs_to, record_undo


class MediaOutcomeUnknown(RuntimeError):
    """非幂等媒体请求已发送但未确认结果；禁止自动换模型或提供者重复提交。"""

    def __init__(self, message: str, *, task_id: str = "") -> None:
        super().__init__(message)
        self.task_id = task_id
        self.model_id = ""

    @property
    def references(self) -> dict[str, str]:
        """只返回已确认的任务号与本地模型 ID，方便按原账户查回任务。"""
        return {k: v for k, v in (("model_id", self.model_id), ("task_id", self.task_id)) if v}


@dataclass(slots=True)
class AdapterRequest:
    """一次媒体 API HTTP 请求（方法 + URL + 查询参数 + JSON 请求体 + 附加请求头）。

    files 非空时按 multipart 表单发送（OpenAI 系 ASR 等协议需要），
    此时 payload 作为普通表单字段随附。
    """

    url: str
    method: str = "POST"
    payload: Optional[Dict[str, Any]] = None
    params: Optional[Dict[str, Any]] = None
    # 协议要求的附加请求头（如 DashScope 异步任务的 X-DashScope-Async）
    headers: Optional[Dict[str, str]] = None
    # multipart 文件字段：{字段名: (文件名, 字节, MIME)}
    files: Optional[Dict[str, Tuple[str, bytes, str]]] = None


def host_root(base_url: str) -> str:
    """取 base_url 的 scheme://netloc 根（接口挂在网关机根路径的协议使用）。"""
    parsed = urlparse(base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def check_base_resp(result: Dict[str, Any], *, provider: str = "MiniMax") -> None:
    """检查 base_resp 错误信封（MiniMax 系 API 的 200-body 错误），非零即抛。"""
    base_resp = result.get("base_resp") or {}
    code = base_resp.get("status_code", 0)
    if code != 0:
        raise RuntimeError(f"{provider} API 错误 ({code}): {base_resp.get('status_msg', '')}")


class NamedAdapter(Protocol):
    """适配器公共特征：协议名。"""

    name: str


AdapterT = TypeVar("AdapterT", bound=NamedAdapter)


class AdapterRegistry(Generic[AdapterT]):
    """媒体协议适配器注册表：register + resolve。

    resolve 语义（image/speech/video/music 四路统一）：显式 protocol 命中即用；
    未命中（media_protocol 字段为多类媒体协议共用，可能填的是其他类的协议名）
    记 DEBUG 后回退 host 规则；全部未命中时返回默认适配器，未注册默认
    （能力非通用，如音乐）则抛 NotImplementedError。
    """

    def __init__(self, kind: str) -> None:
        self._kind = kind
        self._adapters: Dict[str, AdapterT] = {}
        self._host_rules: List[Tuple[str, str]] = []
        self._default: str = ""

    def register(
        self,
        adapter: AdapterT,
        *,
        host_keywords: Tuple[str, ...] = (),
        default: bool = False,
    ) -> None:
        """注册适配器。

        host_keywords: 域名匹配该域及其子域，单段关键字保留主机名包含匹配；
        default: 设为未命中任何规则时的兜底适配器；
        """
        previous = (dict(self._adapters), list(self._host_rules), self._default)

        def undo() -> None:
            self._adapters, self._host_rules, self._default = previous

        record_undo(undo, owner=type(adapter).__module__)
        self._host_rules = [(key, name) for key, name in self._host_rules if name != adapter.name]
        self._adapters[adapter.name] = adapter
        for keyword in host_keywords:
            self._host_rules.append((keyword.strip(".").lower(), adapter.name))
        if default:
            self._default = adapter.name

    def unregister_by_module(self, module: str) -> None:
        """按实现归属移除组件协议及其匹配规则。"""
        names = {name for name, adapter in self._adapters.items()
                 if belongs_to(type(adapter).__module__, module)}
        for name in names:
            self._adapters.pop(name)
        self._host_rules = [(key, name) for key, name in self._host_rules if name not in names]
        if self._default in names:
            self._default = ""

    def resolve(self, base_url: str, protocol: str = "") -> AdapterT:
        """解析适配器：显式 protocol → host 规则 → 默认兜底 → 抛 NotImplementedError。"""
        if protocol:
            if protocol in self._adapters:
                return self._adapters[protocol]
            log(
                f"media_protocol '{protocol}' 不是{self._kind}协议，按 host 规则自动匹配",
                "DEBUG", tag="媒体",
            )
        host = (urlparse(base_url).hostname or "").rstrip(".").lower()
        for keyword, name in self._host_rules:
            if host == keyword or host.endswith("." + keyword) or ("." not in keyword and keyword in host):
                return self._adapters[name]
        if self._default:
            return self._adapters[self._default]
        raise NotImplementedError(f"当前供应商不支持{self._kind}协议（未命中任何适配器规则）")

    def names(self) -> Tuple[str, ...]:
        """返回当前注册的协议名，供配置界面读取运行时能力清单。"""
        return tuple(self._adapters)
