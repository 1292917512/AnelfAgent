"""Web 服务器 -- WebUI 独立 FastAPI 应用，与 HTTP API 适配器使用不同端口。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterator, Optional

import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette._utils import get_route_path
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from core.http_endpoints import handles_own_auth
from core.log import log
from core.path import ConfigPaths
from web.auth_keys import extract_bearer_token, verify_bearer_api_key
from web.static_assets import FrontendAssets

_WEB_DIR = Path(__file__).parent
FRONTEND_DIST = _WEB_DIR / "frontend" / "dist"
_FALLBACK_HTML = (_WEB_DIR / "fallback.html").read_text("utf-8")


def _mount_module_routers(
    app: FastAPI,
    pkg_name: str,
    entry_file: str,
    prefix_tpl: str,
    tag_tpl: str,
) -> None:
    """扫描 pkg_name/*/entry_file 中的 build_router() 并挂载（频道与实体通用）。

    模块自带路由的标准入口：不要求模块已启用，import/挂载失败均降级跳过
    并记录 WARNING，不中断启动。
    """
    import importlib

    pkg_dir = Path(__file__).resolve().parent.parent / pkg_name
    if not pkg_dir.is_dir():
        return
    for item in sorted(pkg_dir.iterdir()):
        if not item.is_dir() or item.name.startswith("_"):
            continue
        if not (item / entry_file).exists():
            continue
        module_path = f"{pkg_name}.{item.name}.{entry_file[:-3]}"
        try:
            mod = importlib.import_module(module_path)
        except Exception as exc:
            log(f"模块路由导入失败: {module_path} - {exc}", "WARNING")
            continue
        build_router = getattr(mod, "build_router", None)
        if not callable(build_router):
            continue
        try:
            _include_module_router(
                app,
                build_router(),
                prefix=prefix_tpl.format(item.name),
                tags=[tag_tpl.format(item.name)],
            )
            log(f"模块路由已挂载: {prefix_tpl.format(item.name)}")
        except Exception as exc:
            log(f"模块路由挂载失败: {item.name} - {exc}", "WARNING")


def _mount_channel_routers(app: FastAPI) -> None:
    """挂载各频道包暴露的 HTTP 路由到 /api/channels/<id>。

    频道模块（channels.<name>.adapter）若提供模块级 ``build_router()``，
    即被挂载 — 不要求频道已启用（例如微信扫码登录需在启用前可用）。
    """
    _mount_module_routers(
        app,
        pkg_name="channels",
        entry_file="adapter.py",
        prefix_tpl="/api/channels/{}",
        tag_tpl="channel-{}",
    )


def _mount_entity_routers(app: FastAPI) -> None:
    """挂载各实体包暴露的 HTTP 路由到 /api/entity/<group>。

    实体模块（entities.<name>.router）若提供模块级 ``build_router()``，即被挂载。
    前缀使用单数 /api/entity/ 以避开 web.routers.entities 的 /api/entities 命名空间。
    """
    _mount_module_routers(
        app,
        pkg_name="entities",
        entry_file="router.py",
        prefix_tpl="/api/entity/{}",
        tag_tpl="entity-{}",
    )


def _mount_one_module_router(app: FastAPI, kind: str, name: str) -> None:
    """运行时挂载单个模块路由（热插入目录时经 EVENT_MODULE_ADDED 触发）。

    已挂载过同名前缀时先摘除再挂载（幂等，代码重导入后路由对象需刷新）。
    """
    import importlib

    if kind == "channel":
        pkg_name, entry_file, prefix_tpl, tag_tpl = (
            "channels", "adapter.py", "/api/channels/{}", "channel-{}",
        )
    else:
        pkg_name, entry_file, prefix_tpl, tag_tpl = (
            "entities", "router.py", "/api/entity/{}", "entity-{}",
        )
    prefix = prefix_tpl.format(name)
    pkg_dir = Path(__file__).resolve().parent.parent / pkg_name
    if not (pkg_dir / name / entry_file).exists():
        return
    try:
        module_path = f"{pkg_name}.{name}.{entry_file[:-3]}"
        mod = sys.modules.get(module_path) or importlib.import_module(module_path)
    except Exception as exc:
        log(f"模块路由导入失败: {module_path} - {exc}", "WARNING")
        return
    build_router = getattr(mod, "build_router", None)
    if not callable(build_router):
        _unmount_module_router(app, prefix)
        return
    previous_routes = None
    previous_auth = dict(getattr(app.state, "module_auth_routes", {}))
    try:
        replacement = build_router()
        if not isinstance(replacement, APIRouter):
            raise TypeError("build_router must return APIRouter")
        previous_routes = list(app.router.routes)
        _unmount_module_router(app, prefix)
        _include_module_router(app, replacement, prefix=prefix, tags=[tag_tpl.format(name)])
        log(f"模块路由已热挂载: {prefix}")
    except Exception as exc:
        if previous_routes is not None:
            app.router.routes[:] = previous_routes
            app.state.module_auth_routes = previous_auth
            app.openapi_schema = None
        log(f"模块路由热挂载失败: {name} - {exc}", "WARNING")


def _include_module_router(app: FastAPI, router: APIRouter, *, prefix: str, tags: list[str]) -> None:
    """挂载模块并记录端点认证声明，保持与路由顺序及 HTTP 方法一致。"""
    auth_routes = [Route(prefix + route.path, endpoint=route.endpoint, methods=route.methods)
                   for route in router.routes if isinstance(route, Route)]
    app.include_router(router, prefix=prefix, tags=list(tags))
    app.openapi_schema = None
    if not hasattr(app.state, "module_auth_routes"):
        app.state.module_auth_routes = {}
    app.state.module_auth_routes[prefix] = auth_routes


def _unmount_module_router(app: FastAPI, prefix: str) -> int:
    """运行时摘除指定前缀的模块路由（热拔除目录时经 EVENT_MODULE_REMOVED 触发）。"""
    routes = app.router.routes
    if hasattr(app.state, "module_auth_routes"):
        app.state.module_auth_routes.pop(prefix, None)

    def _matches(route: Any) -> bool:
        path = getattr(route, "path", "")
        if path == prefix or path.startswith(prefix + "/"):
            return True
        # 新版 FastAPI 懒加载包含（_IncludedRouter）：路由不展开、无 .path，
        # 按 include_context.prefix 匹配（缺失即旧版展开式路由，上方已判）
        ctx = getattr(route, "include_context", None)
        return ctx is not None and getattr(ctx, "prefix", None) == prefix

    doomed = [r for r in routes if _matches(r)]
    for r in doomed:
        routes.remove(r)
    if doomed:
        app.openapi_schema = None
        log(f"模块路由已热卸载: {prefix} ({len(doomed)} 条)")
    return len(doomed)


def _subscribe_module_hotplug(app: FastAPI) -> None:
    """订阅模块热插拔事件：目录增删时同步挂载/摘除模块自带路由。"""
    from core.event_bus import (
        EVENT_MODULE_ADDED,
        EVENT_MODULE_REMOVED,
        event_bus,
    )

    @event_bus.on(EVENT_MODULE_ADDED, owner="web.server")
    async def _on_added(payload: Dict[str, Any]) -> None:
        kind, name = payload.get("kind", ""), payload.get("name", "")
        if kind in ("entity", "channel") and name:
            _mount_one_module_router(app, kind, name)

    @event_bus.on(EVENT_MODULE_REMOVED, owner="web.server")
    async def _on_removed(payload: Dict[str, Any]) -> None:
        kind, name = payload.get("kind", ""), payload.get("name", "")
        if kind in ("entity", "channel") and name:
            prefix = f"/api/channels/{name}" if kind == "channel" else f"/api/entity/{name}"
            _unmount_module_router(app, prefix)


def _make_token(password: str) -> str:
    """根据密码生成确定性 token（跨重启有效）。"""
    return hashlib.sha256(f"anelf-auth:{password}".encode()).hexdigest()[:32]


# auth.password 的 mtime 缓存：避免每请求读盘，文件变更（mtime 改变）时失效重读
_auth_cache: Dict[str, Any] = {"password": "", "mtime": -1.0}


class AuthConfigurationError(RuntimeError):
    """鉴权配置不可读取，拒绝请求直到配置恢复。"""


def _load_auth_password() -> str:
    """读取 auth.password（带 mtime 缓存，空字符串表示不启用密码）。"""
    p = Path(ConfigPaths.WEBUI_CONFIG)
    try:
        stat = p.stat()
        stamp = (str(p.resolve()), stat.st_mtime_ns, stat.st_size)
        if stamp == _auth_cache.get("stamp"):
            return str(_auth_cache["password"])
        config = json.loads(p.read_text("utf-8"))
        auth = config.get("auth", {})
        password = auth.get("password", "")
        if not isinstance(password, str) or (auth.get("strict", False) and not password):
            raise ValueError("invalid auth.password")
    except FileNotFoundError as exc:
        if _auth_cache.get("path") == str(p.resolve()) and _auth_cache.get("password"):
            raise AuthConfigurationError("鉴权配置丢失") from exc
        return ""
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise AuthConfigurationError("鉴权配置不可用") from exc
    _auth_cache.update(password=password, stamp=stamp, path=str(p.resolve()))
    return password


def _ensure_strict_password() -> None:
    """严格模式（auth.strict=true）且密码为空时，生成 32 位随机管理密码并原子写入。

    strict=false（默认）保持现状，不强制密码。
    """
    from web.auth_keys import load_webui_config, save_webui_config

    cfg = load_webui_config()
    auth = cfg.get("auth") or {}
    if not auth.get("strict", False) or auth.get("password", ""):
        return
    password = secrets.token_hex(16)  # 32 位十六进制
    auth["password"] = password
    cfg["auth"] = auth
    save_webui_config(cfg)
    _auth_cache["password"] = password
    _auth_cache["mtime"] = -1.0  # 失效缓存，下次读取时按最新 mtime 重载
    log("WebUI 严格模式已启用：已生成管理密码并写入 config/webui.json，请妥善保管", "WARNING")


_AUTH_EXEMPT = frozenset({
    "/api/auth/login",
    "/api/auth/check",
})


class _AuthMiddleware:
    """只读 HTTP 请求头和路由信息，原样转发上下行 ASGI 流与断连信号。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = get_route_path(scope)
            if path.startswith(("/api/", "/v1")):
                error = self._authorize(Request(scope), path)
                if error is not None:
                    await error(scope, receive, send)
                    return
        await self.app(scope, receive, send)

    @staticmethod
    def _authorize(request: Request, path: str) -> JSONResponse | None:
        if path.startswith("/v1"):
            return _bearer_error(request)
        if path in _AUTH_EXEMPT:
            return None

        module_routes: dict[str, list[Route]] = getattr(request.app.state, "module_auth_routes", {})
        for prefix, routes in module_routes.items():
            if path != prefix and not path.startswith(prefix + "/"):
                continue
            for route in routes:
                matched, _ = route.matches(request.scope)
                if matched == Match.FULL:
                    if handles_own_auth(route.endpoint):
                        return None
                    break

        try:
            password = _load_auth_password()
        except AuthConfigurationError:
            return JSONResponse({"error": "auth_configuration_unavailable"}, status_code=503)
        if password and request.cookies.get("_anelf_token", "") != _make_token(password):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return None


def _bearer_error(request: Request) -> JSONResponse | None:
    """独立校验 /v1 的 Bearer API Key。"""
    if request.method == "OPTIONS":
        return None
    token = extract_bearer_token(request.headers.get("authorization", ""))
    if verify_bearer_api_key(token):
        return None
    return JSONResponse(
        {"error": {
            "message": "Invalid API key",
            "type": "invalid_request_error",
            "code": "invalid_api_key",
        }},
        status_code=401,
    )


def _register_domain_error_handlers(app: FastAPI) -> None:
    """注册领域异常 → HTTP 响应的统一转换（路由内不再逐个 try/except）。"""
    from services.data_migration import MigrationError
    from services.database import DatabaseError
    from services.volume_ops import VolumeOperationError

    @app.exception_handler(DatabaseError)
    async def _database_error_handler(request: Request, exc: DatabaseError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.exception_handler(MigrationError)
    async def _migration_error_handler(request: Request, exc: MigrationError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.exception_handler(VolumeOperationError)
    async def _volume_error_handler(request: Request, exc: VolumeOperationError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


def create_app() -> FastAPI:
    """创建 WebUI FastAPI 应用。"""
    from core.realtime_hub import publish
    from services.model import watch_model_changes
    from services.workspace_activity import workspace_activity

    def notify_models_changed() -> None:
        publish({"event": "models_changed"}, supersedes=lambda frame: frame.get("event") == "models_changed")

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        workspace_activity.start()
        try:
            with watch_model_changes(notify_models_changed):
                yield
        finally:
            workspace_activity.stop()

    app = FastAPI(title="AnelfAgent WebUI", version="1.0.0", lifespan=lifespan)

    @app.exception_handler(AuthConfigurationError)
    async def _auth_config_error(request: Request, exc: AuthConfigurationError) -> JSONResponse:
        return JSONResponse({"error": "auth_configuration_unavailable"}, status_code=503)

    _ensure_strict_password()
    _register_domain_error_handlers(app)
    app.add_middleware(_AuthMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from web.routers import api_router
    from web.routers.v1_responses import router as v1_responses_router

    app.include_router(api_router)
    app.include_router(v1_responses_router, prefix="/v1")

    _mount_channel_routers(app)
    _mount_entity_routers(app)
    _subscribe_module_hotplug(app)

    @app.get("/health")
    async def health() -> Dict[str, str]:
        return {"status": "ok"}

    if FRONTEND_DIST.exists():
        # index.html 禁缓存且每次从磁盘读取: 新构建会删除旧哈希chunk,
        # 浏览器缓存或服务端驻留内存的旧入口HTML都会引用已不存在的chunk导致白屏;
        # assets/* 带哈希指纹可长期缓存
        _NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}

        def _index_html() -> str:
            return (FRONTEND_DIST / "index.html").read_text("utf-8")

        @app.get("/")
        async def root() -> RedirectResponse:
            return RedirectResponse("/webui/")

        app.mount(
            "/webui/assets",
            GZipMiddleware(FrontendAssets(directory=str(FRONTEND_DIST / "assets")), minimum_size=1024, compresslevel=6),
            name="webui-assets",
        )

        @app.get("/webui/{path:path}")
        async def webui_spa(path: str) -> Response:
            """SPA fallback: all /webui/* routes return index.html."""
            root_path = FRONTEND_DIST.resolve()
            file_path = (root_path / path).resolve()
            if not file_path.is_relative_to(root_path):
                raise HTTPException(status_code=404)
            if file_path.is_file():
                content = file_path.read_bytes()
                suffix = file_path.suffix
                media = {
                    ".js": "application/javascript",
                    ".css": "text/css",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".ico": "image/x-icon",
                    ".json": "application/json",
                }.get(suffix, "application/octet-stream")
                return Response(content=content, media_type=media)
            return HTMLResponse(_index_html(), headers=_NO_CACHE)

        @app.get("/webui")
        async def webui_root() -> HTMLResponse:
            return HTMLResponse(_index_html(), headers=_NO_CACHE)
    else:
        @app.get("/")
        async def fallback() -> HTMLResponse:
            return HTMLResponse(_FALLBACK_HTML)

        @app.get("/webui/{path:path}")
        async def webui_fallback(path: str) -> HTMLResponse:
            return HTMLResponse(_FALLBACK_HTML)

    return app


async def register_webui_channel() -> None:
    """启动已注册的 WebUI 频道（由 bootstrap register_channels 统一注册）。"""
    try:
        from agent.channel import get_channel_manager
        cm = get_channel_manager()
        if "webui" in cm.list_channels():
            await cm.start_channel("webui")
            log("WebUI 频道已启动")
        else:
            from channels.webui import WebUIChannel
            channel = WebUIChannel()
            cm.register(channel)
            await cm.start_channel("webui")
            log("WebUI 频道已注册并启动")
    except Exception as e:
        log(f"WebUI 频道启动失败: {e}", "WARNING")


def _load_server_config() -> tuple[str, int]:
    """从 config/webui.json 读取 host/port。"""
    host, port = "0.0.0.0", 8092
    p = Path(ConfigPaths.WEBUI_CONFIG)
    if p.exists():
        try:
            cfg = json.loads(p.read_text("utf-8")).get("server", {})
            host, port = cfg.get("host", host), int(cfg.get("port", port))
        except Exception as e:
            log(f"WebUI 服务器配置加载失败: {e}", "DEBUG")
    host = os.environ.get("ANELF_WEBUI_HOST", host)
    port = int(os.environ.get("ANELF_WEBUI_PORT", port))
    if not 1 <= port <= 65535:
        raise ValueError("WebUI port must be between 1 and 65535")
    return host, port


class _QuietServer(uvicorn.Server):
    """跳过 uvicorn 自带的信号处理，由 Application 宿主统一管理关闭流程。"""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class WebServerService:
    """WebUI 服务器长驻服务：start 后台拉起，stop 优雅关停（超时兜底取消）。"""

    def __init__(self, stop_timeout: float = 10.0) -> None:
        self._server: Optional[uvicorn.Server] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_timeout = stop_timeout
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        """创建后台服务任务（host/port 从 config/webui.json 读取）。"""
        if self._task and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._serve(), name="agent.web_server")

    async def stop(self) -> None:
        """请求优雅关停并等待退出，超时强制取消。"""
        self._stopping.set()
        if self._server is not None:
            self._server.should_exit = True
        task = self._task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(task, timeout=self._stop_timeout)
        except asyncio.TimeoutError:
            log("Web 服务器关停超时，已强制取消", "WARNING")
        except (asyncio.CancelledError, Exception) as exc:
            log(f"Web 服务器关停异常: {exc}", "WARNING")

    async def _serve(self) -> None:
        if self._stopping.is_set():
            return
        try:
            host, port = _load_server_config()
            await register_webui_channel()
            if self._stopping.is_set():
                return
            # 给 ASGI 的请求排空设置独立期限，在宿主强制取消前留出 lifespan 清理时间。
            config = uvicorn.Config(
                create_app(), host=host, port=port, log_level="warning",
                timeout_graceful_shutdown=min(3, max(0, int(self._stop_timeout - 1))),
            )
            server = _QuietServer(config)
            self._server = server
            log(f"WebUI 正在监听 {host}:{port}，本机入口 http://127.0.0.1:{port}")
            await server.serve()
            if not self._stopping.is_set():
                self._request_fail_fast(f"WebUI 意外停止监听 {host}:{port}，进程将退出")
        except (SystemExit, Exception) as exc:
            # uvicorn 在端口绑定失败时可能抛出 SystemExit，仍须由宿主逆序收尾。
            if not self._stopping.is_set():
                self._request_fail_fast(f"Web 服务器异常退出: {type(exc).__name__}: {exc}")
        finally:
            self._server = None

    def _request_fail_fast(self, reason: str) -> None:
        """半活实例熔断：请求进程优雅关停（外层守护按退出码决策重试）。"""
        from core.lifecycle import Lifecycle
        log(f"{reason}", "CRITICAL", tag="启动")
        Lifecycle.request_shutdown()
