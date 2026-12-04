"""原生实时连接的目标解析。模型别名、远端模型、端点和密钥在一次选择中绑定。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


@dataclass(frozen=True, slots=True)
class NativeConnection:
    model: str
    url: str
    api_key: str = field(repr=False)


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = {"wss": "https", "ws": "http"}.get(parsed.scheme, parsed.scheme)
    if scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("实时端点需要具有有效主机名的 HTTP(S) 或 WS(S) 地址")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, parsed.hostname, port


def websocket_url(base_url: str, path: str) -> str:
    parsed = urlsplit(base_url)
    scheme, _, _ = _origin(base_url)
    return urlunsplit(("wss" if scheme == "https" else "ws", parsed.netloc, path, "", ""))


def with_query(url: str, key: str, value: str) -> str:
    parsed = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != key]
    query.append((key, value))
    return urlunsplit(parsed._replace(query=urlencode(query)))


def key_for_endpoint(url: str) -> str:
    """仅使用同源凭据。多个账号共用地址时须用模型配置 ID 明确选择。"""
    from agent.llm import get_llm_manager

    origin = _origin(url)
    keys: set[str] = set()
    for provider in get_llm_manager().list_providers():
        base = provider["base_url"]
        if not base or not provider["api_key"]:
            continue
        try:
            same_origin = _origin(base) == origin
        except ValueError:
            continue
        if same_origin:
            keys.add(provider["api_key"])
    if len(keys) > 1:
        raise ValueError("实时端点对应多个供应商账号，请指定该账号下的模型配置 ID")
    return next(iter(keys), "")


def resolve_connection(
    model: str, *, configured_url: str, api_key: str, default_url: str,
    provider_url: Callable[[str], str], default_key: Callable[[], str] | None = None,
) -> NativeConnection:
    """显式 WS 地址优先。模型级密钥与其供应商同源，组件级密钥只用于协议的官方端点。"""
    from agent.llm import get_llm_manager

    url = configured_url.strip()
    if url and urlsplit(url).scheme not in {"ws", "wss"}:
        raise ValueError("实时 WS 端点需使用 ws:// 或 wss://")
    if url:
        _origin(url)
    manager = get_llm_manager()
    client = manager.get_client(model)
    if client is not None and not client.config.enabled:
        raise ValueError(f"实时模型配置已停用: {model}")
    if client is None:
        matches = manager.clients_for_remote_model(model)
        if url:
            matches = [c for c in matches if c.config.base_url and _origin(c.config.base_url) == _origin(url)]
        if len(matches) > 1:
            raise ValueError("远端模型名对应多个配置，请指定实时模型的本地配置 ID")
        client = next(iter(matches), None)
    key: str | None = api_key or None
    if client is not None:
        cfg = client.config
        model = cfg.model or cfg.name
        if cfg.base_url:
            url = url or provider_url(cfg.base_url)
            if _origin(url) == _origin(cfg.base_url):
                key = api_key or cfg.api_key
    url = url or default_url
    if key is None:
        key = key_for_endpoint(url)
    if not key and default_key is not None and _origin(url) == _origin(default_url):
        key = default_key()
    return NativeConnection(model, url, key)
