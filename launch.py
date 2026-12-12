"""AnelfAgent 进程入口 — 装配 Application 宿主并运行。

职责仅限组合根：进程级准备（参数 / 日志 / faulthandler）→ 声明启动步骤
（地基 / bootstrap 子流程 / 权限规则 / 用户 hooks / Web 服务注册）→
注入关停前置钩子 → ``app.run()``。长驻服务的启动与回收全部由
Lifecycle 宿主承载（见 core/application.py 与 core/lifecycle.py）。
"""
import argparse
import asyncio
import contextlib
import faulthandler
import os
import signal
import sys
import warnings
from pathlib import Path

# 取消urllib3的无效报错提示
warnings.filterwarnings("ignore", message="urllib3.*doesn't match a supported version")

from core.application import Application
from core.config import ConfigManager
from core.instance_guard import acquire_instance, release_instance
from core.log import enable_file_logging, level_emoji, log, set_log_level

_PID_FILE = Path(__file__).resolve().parent / "logs" / "anelf.pid"


def _setup_faulthandler() -> None:
    """启用故障转储：致命错误自动打印堆栈；运行期可 kill -USR1 <pid> 在线抓全线程栈。"""
    faulthandler.enable()
    register = getattr(faulthandler, "register", None)
    sigusr1 = getattr(signal, "SIGUSR1", None)
    if register is not None and sigusr1 is not None:
        with contextlib.suppress(ValueError, OSError, RuntimeError):
            register(sigusr1, all_threads=True)


def create_application(args: argparse.Namespace) -> Application:
    """装配应用：启动步骤注册到 startup 流程，关停前置钩子注入宿主。"""
    app = Application()
    cli_mode = bool(getattr(args, "cli", False))

    @app.startup.node(skip_on_error=False)
    async def init_foundation() -> None:
        """初始化配置中心并开启文件日志。"""
        from core.async_helper import register_shared_executor
        from core.lifecycle import Lifecycle
        from core.loop_monitor import LoopMonitor
        if cli_mode:
            os.environ["ANELF_CLI_ENABLED"] = "true"
        register_shared_executor()
        monitor = LoopMonitor()
        Lifecycle.register("event_loop_monitor", monitor, on_start=monitor.start, cleanup=monitor.stop)
        ConfigManager.initialize()
        enable_file_logging()

    @app.startup.node(skip_on_error=False)
    async def acquire_single_instance() -> None:
        """获取单实例所有权；仍存活或正在关停的实例不可被接管。"""
        acquire_instance(_PID_FILE, Path(__file__).resolve().parent)
        from core.host_control import register_host_control

        def request_host_restart() -> dict[str, object]:
            from entities.devops.service import request_restart
            return request_restart(source="launcher")

        def host_web_url() -> str:
            if args.no_webui:
                return ""
            from web.server import _load_server_config
            host, port = _load_server_config()
            host = "127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host
            return f"http://{'[' + host + ']' if ':' in host else host}:{port}/webui/"

        register_host_control(Path(__file__).resolve().parent, restart=request_host_restart, web_url=host_web_url)

    @app.startup.node(skip_on_error=False)
    async def run_bootstrap() -> None:
        """执行运行时组装（agent/runtime/bootstrap.py 子流程）。"""
        from agent.storage.migration import finalize_pending_migration

        def assign_volume(volume_id: str, path: str) -> None:
            from agent.runtime.volumes import ensure_volume_modules
            from core.storage_volume import get_volume_registry
            ensure_volume_modules()
            get_volume_registry().write_location(volume_id, path)

        await asyncio.to_thread(finalize_pending_migration, assign_volume)
        from agent.runtime.bootstrap import create_bootstrap
        result = await create_bootstrap().execute()
        if not result.success:
            failed = ", ".join(r.name for r in result.results if r.error is not None)
            raise RuntimeError(f"运行时初始化失败: {failed}")

    @app.startup.node(skip_on_error=False)
    async def init_approval_rules() -> None:
        """加载权限规则并启动热更新监听。"""
        from agent.approval import get_approval_gate
        from agent.approval.rules import rules_path
        from agent.channel.config_watcher import get_config_watcher

        gate = get_approval_gate()
        path = rules_path()
        get_config_watcher().watch(path, lambda: gate.reload_rules(path))
        log(f"权限规则已加载，自动评审已就绪 ({len(gate.get_rule_set().rules)} 条)", tag="权限")

    @app.startup.node(skip_on_error=False)
    async def init_user_hooks() -> None:
        """加载 config/hooks.json 并启动热更新监听。"""
        from agent.channel.config_watcher import get_config_watcher
        from agent.hooks import reload_hooks
        from core.path import ConfigPaths

        hooks_path = str(ConfigPaths.HOOKS)
        reload_hooks(hooks_path)
        # 无条件监听：watcher 轮询路径，启动时不存在、运行中新建也能捕获
        def on_hooks_changed() -> None:
            reload_hooks(hooks_path)

        get_config_watcher().watch(hooks_path, on_hooks_changed)
        log(f"用户 hooks 热更新监听已启动: {hooks_path}", tag="Hook")

    if not args.no_webui:
        @app.startup.node(skip_on_error=False)
        async def register_web_service() -> None:
            """Web 服务器注册进 Lifecycle（on_start 拉起 / cleanup 关停）。"""
            from core.lifecycle import Lifecycle
            from services.database import register_lifecycle as register_database_lifecycle
            from services.volume_ops import register_lifecycle as register_volume_lifecycle
            from web.server import WebServerService

            register_database_lifecycle()
            register_volume_lifecycle()
            service = WebServerService()
            Lifecycle.register(
                "web_server", service,
                on_start=service.start, cleanup=service.stop,
            )

    if cli_mode:
        @app.startup.node(skip_on_error=False, depends_on=["run_bootstrap"])
        async def register_cli_input() -> None:
            """把终端输入接入已启动的频道与应用生命周期。"""
            from channels.cli.adapter import run_cli
            from core.lifecycle import Lifecycle

            input_task: asyncio.Task[None] | None = None

            def start_cli_input() -> None:
                nonlocal input_task
                input_task = asyncio.create_task(run_cli(), name="agent.cli_input")

                def on_cli_done(task: asyncio.Task[None]) -> None:
                    if task.cancelled():
                        return
                    error = task.exception()
                    if error is not None:
                        log(f"终端输入已停止: {error}", "ERROR", tag="通道")
                    Lifecycle.request_shutdown()

                input_task.add_done_callback(on_cli_done)

            async def stop_cli_input() -> None:
                if input_task is not None:
                    if not input_task.done():
                        input_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await input_task

            Lifecycle.register(
                "cli_input", None,
                on_start=start_cli_input, cleanup=stop_cli_input,
            )

    def _silence_shutdown_logs() -> None:
        """屏蔽 uvicorn 关停噪音与事件循环晚期异常回调。"""
        import logging
        logging.getLogger("uvicorn.error").disabled = True
        asyncio.get_running_loop().set_exception_handler(lambda _l, _c: None)

    app.on_pre_shutdown("silence_shutdown_logs", _silence_shutdown_logs)

    from agent.runtime.bootstrap import cancel_background_tasks
    app.on_pre_shutdown("cancel_background_tasks", cancel_background_tasks)

    # 实例锁在全部服务回收之后释放：前置释放的窗口期里，新启动实例的
    # 守卫看不到"正在优雅退出的旧实例"，会撞上端口与双写存储
    app.on_post_shutdown("release_instance", lambda: release_instance(_PID_FILE))

    return app


def main(argv: list[str] | None = None) -> None:
    """进程级准备：解析参数、设置日志、启用 faulthandler，然后进入异步主流程。"""
    parser = argparse.ArgumentParser(description='AnelfAgent')
    parser.add_argument('--log-level', choices=level_emoji.keys(), default='DEBUG')
    parser.add_argument('--no-webui', action='store_true', help='不启动 WebUI')
    parser.add_argument('--cli', action='store_true', help='启用终端交互频道')
    args = parser.parse_args(argv)
    set_log_level(args.log_level)
    _setup_faulthandler()

    app = create_application(args)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        pass

    from core.lifecycle import RESTART_EXIT_CODE, Lifecycle
    if Lifecycle.restart_requested() and not Lifecycle.shutdown_blockers():
        log(f"收到重启请求，以退出码 {RESTART_EXIT_CODE} 退出（由外层启动脚本重新拉起）", tag="重启")
        # 第三方库可能残留非守护线程，SystemExit 会永久阻塞在解释器关闭的 join 上，故直接退出
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(RESTART_EXIT_CODE)
    if app.last_startup is not None and not app.last_startup.success:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
