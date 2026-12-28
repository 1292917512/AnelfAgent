"""网页抓取设施：SSRF 防护、受限读取、正文提取。

builtin 读取提供者的实现底座，同时供 web_request / extract_page_links /
web_download 工具复用（这些工具在本机发起请求，不经提供者矩阵）。

模型可见：本机请求按 HTTP 状态归因，只有通用请求保留有界响应正文。
Token 影响：仅错误状态和短提示，正常结果无增量。
缓存影响：仅工具结果，不修改稳定前缀。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from core.config import ConfigManager
from core.network import ProxyMode
from core.tool_errors import ErrorCause, error_from_exception, tool_error

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# SSRF 防护开启时响应体流式读取的字节上限
_SSRF_MAX_BODY_BYTES = 4 * 1024 * 1024


class RobotsDisallowed(Exception):
    """robots.txt 合规检查未通过。"""


class PageHTTPError(RuntimeError):
    """已收到目标响应，但其 HTTP 状态不允许提取成功正文。"""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"读取网页失败（HTTP {status_code}）")


def http_status_cause(status: int) -> ErrorCause:
    """按目标实际响应归因，保留原始状态码供调用者判断。"""
    if status in (404, 410):
        return ErrorCause.NOT_FOUND
    if status in (401, 403, 407):
        return ErrorCause.PERMISSION
    if status in (408, 504):
        return ErrorCause.TIMEOUT
    if status in (400, 405, 411, 413, 414, 415, 416, 422):
        return ErrorCause.PARAM
    if 400 <= status < 500:
        return ErrorCause.STATE
    return ErrorCause.NETWORK


def request_error(exc: Exception, action: str, *, read_only: bool = True, hint: str = "") -> str:
    """呈现本机请求实际获得的状态或传输异常，路由信息取自失败的请求。"""
    import httpx

    from core.sanitizer import sanitize_text

    if isinstance(exc, PageHTTPError):
        status = exc.status_code
        return tool_error(
            f"{action}失败（HTTP {status}）", status_code=status, code=f"HTTP_{status}",
            retryable=False, hint=hint or None, cause=http_status_cause(status),
        )
    if not isinstance(exc, httpx.TransportError):
        return error_from_exception(exc, action=action, hint=hint or None)
    try:
        route = exc.request.extensions.get("network_route", {})
    except RuntimeError:  # 第三方传输层可能没有把原请求附到异常。
        route = {}
    path = route.get("path") if isinstance(route, dict) else None
    hint = hint or "结合异常类型检查网络连接、目标服务与适用的代理配置。"
    if not read_only:
        hint += "写请求的结果未知，请先核验是否生效。"
    return tool_error(
        f"{action}失败（{type(exc).__name__}）：{sanitize_text(str(exc))[:240] or '未取得完整响应'}",
        cause=ErrorCause.TIMEOUT if isinstance(exc, httpx.TimeoutException) else ErrorCause.NETWORK,
        retryable=False, hint=hint, network_path=path if path in ("direct", "proxy") else None,
        outcome="unknown",
    )


def ssrf_protection_enabled() -> bool:
    """SSRF 防护开关（retrieval_ssrf_protection，默认开）。"""
    try:
        return bool(ConfigManager.get("retrieval_ssrf_protection", True))
    except Exception:
        return True


def check_ssrf_url(url: str) -> Optional[str]:
    """SSRF 检查：解析目标 host 的 IP，拒绝回环/内网/链路本地等受限地址。

    Returns:
        拦截原因，未拦截返回 None

    Raises:
        ConnectionError: 本机 DNS 查询失败，当前地址无法完成校验。
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse
    host = urlparse(url).hostname
    if not host:
        return "URL 缺少主机名"
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ConnectionError(f"本机 DNS 解析失败：{host}（{exc}），未能校验当前地址") from exc
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (ip.is_loopback or ip.is_private or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            return f"SSRF 防护拦截: {host} 解析到受限地址 {ip_str}"
    return None


def _read_body_limited(resp: Any, max_bytes: int = _SSRF_MAX_BODY_BYTES) -> str:
    """流式读取响应体，按字节上限截断后解码（避免先全量加载到内存）。"""
    buf = bytearray()
    for chunk in resp.iter_bytes(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            break
    return bytes(buf[:max_bytes]).decode(resp.encoding or "utf-8", errors="replace")


def fetch(
    url: str,
    *,
    method: str = "GET",
    content: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
    proxy_mode: ProxyMode = "system",
    max_redirects: int = 5,
) -> Tuple[int, str, str, str]:
    """按网络规则请求（SSRF 开启时逐跳校验重定向、流式读取按字节上限截断）。

    Returns:
        (status_code, final_url, content_type, body_text)
    """
    from core.network import network_client
    ssrf = ssrf_protection_enabled()
    if ssrf:
        err = check_ssrf_url(url)
        if err:
            raise PermissionError(err)
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    with network_client(
        timeout=float(timeout),
        follow_redirects=not ssrf,
        headers=req_headers,
        proxy_mode=proxy_mode,
    ) as client:
        if not ssrf:
            resp = client.request(method, url, content=content)
            return resp.status_code, str(resp.url), resp.headers.get("content-type", ""), resp.text
        from urllib.parse import urljoin
        for _ in range(max_redirects):
            err = check_ssrf_url(url)
            if err:
                raise PermissionError(err)
            with client.stream(method, url, content=content, follow_redirects=False) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location", "")
                    if not location:
                        raise ValueError(f"重定向响应缺少 Location: {url}")
                    url = urljoin(str(resp.url), location)
                    if resp.status_code in (301, 302, 303):
                        method, content = "GET", None
                    continue
                body = _read_body_limited(resp)
                return resp.status_code, str(resp.url), resp.headers.get("content-type", ""), body
    raise ValueError(f"重定向次数过多 (上限 {max_redirects})")


def download_to_file(
    url: str,
    dest_path: str,
    max_bytes: int,
    *,
    timeout: float = 30.0,
    proxy_mode: ProxyMode = "system",
    max_redirects: int = 5,
) -> Tuple[int, str, int]:
    """流式下载到同目录临时文件，逐跳校验，通过大小检查且读取完整后发布。

    Returns:
        (status_code, final_url, written_bytes)
    """
    from pathlib import Path
    from urllib.parse import urljoin

    from core.file_utils import atomic_binary_writer
    from core.network import network_client
    ssrf = ssrf_protection_enabled()
    if ssrf:
        err = check_ssrf_url(url)
        if err:
            raise PermissionError(err)
    with network_client(
        timeout=float(timeout),
        follow_redirects=False,
        headers={"User-Agent": _USER_AGENT},
        proxy_mode=proxy_mode,
    ) as client:
        for _ in range(max_redirects):
            if ssrf:
                err = check_ssrf_url(url)
                if err:
                    raise PermissionError(err)
            with client.stream("GET", url, follow_redirects=False) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location", "")
                    if not location:
                        raise ValueError(f"重定向响应缺少 Location: {url}")
                    url = urljoin(str(resp.url), location)
                    continue
                if resp.status_code >= 400:
                    raise PageHTTPError(resp.status_code)
                content_length = resp.headers.get("content-length", "")
                if content_length.isdigit() and int(content_length) > max_bytes:
                    raise ValueError(f"文件超过大小限制 ({max_bytes // 1024 // 1024}MB)")
                written = 0
                with atomic_binary_writer(Path(dest_path)) as f:
                    for chunk in resp.iter_bytes(65536):
                        written += len(chunk)
                        if written > max_bytes:
                            raise ValueError(f"文件超过大小限制 ({max_bytes // 1024 // 1024}MB)")
                        f.write(chunk)
                return resp.status_code, str(resp.url), written
    raise ValueError(f"重定向次数过多 (上限 {max_redirects})")


def read_page(
    url: str,
    *,
    timeout: int = 15,
    extract_mode: str = "markdown",
    proxy_mode: ProxyMode = "system",
    respect_robots: bool = False,
) -> Dict[str, Any]:
    """直连抓取并提取可读正文（builtin 读取提供者实现），返回完整内容不分块。

    分块截断（start_index/max_chars）由工具层统一施加，与提供者无关。
    """
    if respect_robots:
        from agent.retrieval.robots import is_allowed
        allowed, detail = is_allowed(url, proxy_mode=proxy_mode)
        if not allowed:
            raise RobotsDisallowed(f"robots.txt 合规检查未通过: {detail}")

    _status, final_url, content_type, body = fetch(
        url, timeout=float(timeout), proxy_mode=proxy_mode)
    if _status >= 400:
        raise PageHTTPError(_status)

    if "application/json" in content_type or extract_mode == "raw":
        return {
            "url": final_url,
            "content_type": content_type,
            "extract_mode": "raw",
            "content": body,
            "raw_length": len(body),
        }

    if "text/" not in content_type:
        raise ValueError(f"不支持的内容类型: {content_type}")

    from agent.retrieval.extractor import (
        _bs4_to_text,
        _simple_html_to_text,
        extract_page_metadata,
        extract_readable_content,
        html_to_markdown,
    )

    meta = extract_page_metadata(body, final_url)
    title: Optional[str] = meta.get("title")
    content_html = body
    readable = extract_readable_content(body, final_url)
    if readable:
        title = title or readable[0]
        content_html = readable[1]

    if extract_mode == "markdown":
        text = html_to_markdown(content_html)
    else:
        text = _bs4_to_text(content_html) or _simple_html_to_text(content_html)

    result: Dict[str, Any] = {
        "url": final_url,
        "extract_mode": extract_mode,
        "content": text,
        "raw_length": len(body),
    }
    if title:
        result["title"] = title
    for field in ("description", "author", "published"):
        if meta.get(field):
            result[field] = meta[field]
    return result
