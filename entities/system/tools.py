"""环境信息实体 — 系统信息、Python 环境、Git 管理、日志查询。

自检策略（模块加载时执行，极低开销）：
- Git 工具：检测到 git 命令才注册，避免在无 git 环境下污染工具池

模型可见：包名检索与分页回执、安装和卸载的退出码与输出。
Token 影响：查询参数增加数十 token，按包名查询可省去整页无关包信息。
缓存影响：分页和包状态只进入工具回执，工具定义不随环境变化。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil

from core.log import log
from entities._sdk import ErrorCause, entity, error_from_exception, get_context_usage, tool, tool_error

# 耦合点：读取文件系统实体的沙箱配置需访问其模块级私有成员
# （entities 内部允许直接 import 模块级私有成员，集中在此声明）
from entities.filesystem import shell_state as _shell_state
from entities.filesystem import tools as _fs_tools

_GIT_AVAILABLE = shutil.which("git") is not None

entity("environment", "环境信息 - 系统信息、工作区路径、Python 环境、Git 配置、日志查询")


# ── 系统信息 ─────────────────────────────────────────────────────────

@tool(name="get_workspace_info", concurrency_safe=True, group="environment")
def get_workspace_info() -> str:
    """获取工作区路径信息：工作区根目录绝对路径、Shell 当前工作目录、平台与沙箱状态。

    文件工具的相对路径与 Shell 的初始工作目录均基于工作区根目录；
    执行文件/命令操作前如不确定当前位置，可先调用本工具确认，避免猜测系统路径。
    """
    try:
        from core.path import workspace_root

        root = os.path.abspath(workspace_root())
        shell_cwd = root
        sandbox = True
        try:
            _fs_tools._load_config()
            sandbox = _fs_tools._SANDBOX
            shell_cwd = _shell_state.get_cwd(root, sandbox=sandbox)
        except Exception:
            log("get_workspace_info 异常已忽略", "DEBUG")
        return json.dumps({
            "workspace_root": root,
            "shell_cwd": shell_cwd,
            "platform": f"{platform.system().lower()} ({platform.machine()})",
            "sandbox_enabled": sandbox,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取工作区信息")


@tool(name="get_system_info", concurrency_safe=True, group="environment")
def get_system_info() -> str:
    """获取当前操作系统的基本信息，包括系统类型、版本、架构、主机名等。"""
    try:
        info = {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "hostname": platform.node(),
            "python_version": platform.python_version(),
            "cwd": os.getcwd(),
        }
        return json.dumps(info, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取系统信息")


# ── Python 环境 ──────────────────────────────────────────────────────

@tool(name="get_python_status", concurrency_safe=True, group="environment")
def get_python_status() -> str:
    """获取当前系统的 Python 环境状态，包括版本、虚拟环境、包管理器（uv/pip/conda）等。

    若结果中 managed_by 为 "uv"（uv 管理的 venv 默认不含 pip，属正常状态），
    安装依赖必须使用 uv add（写入 pyproject.toml/uv.lock）或 uv pip install，
    禁止 pip install / ensurepip——pip 安装的包不受 uv.lock 追踪，会被 uv sync 清除。
    """
    try:
        from entities.system.python_service import get_python_status as _get
        return json.dumps(_get(), ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="获取 Python 环境状态")


@tool(name="list_python_packages", concurrency_safe=True, group="environment")
def list_python_packages(query: str = "", offset: int = 0, limit: int = 100) -> str:
    """按包名查当前 Python 环境中的已安装包及版本。

    Args:
        query: 包名片段，忽略大小写及连字符、下划线、点号的差别。
        offset: 从 0 开始，翻页时沿用相同查询并传入上次返回的 next_offset。
        limit: 每页 1 至 100 个。
    """
    if offset < 0 or not 1 <= limit <= 100:
        return tool_error("offset 不能为负，limit 须在 1 至 100 之间", cause=ErrorCause.PARAM, retryable=False)
    try:
        from entities.system.python_service import get_installed_packages
        packages = get_installed_packages()
        if query.strip():
            needle = _package_key(query.strip())
            packages = [p for p in packages if needle in _package_key(p["name"])]
        page = packages[offset:offset + limit]
        result: dict[str, object] = {"packages": page, "total": len(packages)}
        if offset + len(page) < len(packages):
            result["next_offset"] = offset + len(page)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出已安装包")


def _package_key(name: str) -> str:
    """Python 分发包名称的标准化比较键。"""
    return re.sub(r"[-_.]+", "-", name.casefold())


@tool(name="get_pip_mirror_info", concurrency_safe=True, group="environment")
def get_pip_mirror_info() -> str:
    """获取当前 pip 镜像源配置信息（仅适用于 pip 管理的环境；uv 管理的环境镜像走 uv 索引配置）。"""
    try:
        from entities.system.python_service import get_pip_config
        return json.dumps(get_pip_config(), ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="获取 pip 镜像配置")


@tool(name="install_python_packages", group="environment", timeout=620.0)
def install_python_packages(packages: str) -> str:
    """向当前 Python 环境安装包（uv 管理环境走 uv pip install，其余走 pip install）。

    适用于运行时依赖缺失的场景（如本地模型推理需要 onnxruntime）；
    安装完成后新包即刻可用。可先用 list_python_packages 确认现状。

    Args:
        packages: 要安装的包名（多个用空格分隔，如 "onnxruntime"；可带版本约束）
    """
    specs = [p for p in (s.strip() for s in packages.split()) if p]
    if not specs:
        return error_from_exception(ValueError("未指定要安装的包"), action="安装 Python 包")
    try:
        from entities.system.python_service import install_packages
        result = install_packages(specs)
        payload = {
            "ok": result.ok,
            "packages": specs,
            "returncode": result.returncode,
            "stdout": result.stdout[-2000:],
            "stderr": result.stderr[-2000:],
        }
        return json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"安装 Python 包 {packages}")


@tool(name="uninstall_python_packages", group="environment", timeout=300.0)
def uninstall_python_packages(packages: str) -> str:
    """从当前 Python 环境卸载包（uv 管理环境走 uv pip uninstall，其余走 pip uninstall）。

    Args:
        packages: 要卸载的包名（多个用空格分隔）
    """
    specs = [p for p in (s.strip() for s in packages.split()) if p]
    if not specs:
        return error_from_exception(ValueError("未指定要卸载的包"), action="卸载 Python 包")
    try:
        from entities.system.python_service import uninstall_packages
        result = uninstall_packages(specs)
        return json.dumps({
            "ok": result.ok, "packages": specs,
            "returncode": result.returncode,
            "stdout": result.stdout[-2000:], "stderr": result.stderr[-2000:],
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"卸载 Python 包 {packages}")


# ── Git 管理（仅在检测到 git 命令时注册）────────────────────────────

if _GIT_AVAILABLE:
    @tool(name="get_git_config", concurrency_safe=True, group="environment")
    def get_git_config() -> str:
        """获取 Git 全局配置，包括用户名、邮箱、代理设置等。"""
        try:
            from entities.system.git_service import get_user_config
            return json.dumps(get_user_config(), ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="获取 Git 配置")

    @tool(name="set_git_config", group="environment")
    def set_git_config(key: str, value: str) -> str:
        """设置 Git 全局配置项。

        Args:
            key: 配置键名，如 user.name、user.email、http.proxy
            value: 配置值
        """
        try:
            from entities.system.git_service import git_config_set
            ok, msg = git_config_set(key, value)
            return json.dumps({"ok": ok, "message": msg}, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="设置 Git 配置")

    @tool(name="unset_git_config", group="environment")
    def unset_git_config(key: str) -> str:
        """删除 Git 全局配置项。

        Args:
            key: 要删除的配置键名
        """
        try:
            from entities.system.git_service import git_config_unset
            ok, msg = git_config_unset(key)
            return json.dumps({"ok": ok, "message": msg}, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="删除 Git 配置")

    @tool(name="set_git_proxy", group="environment")
    def set_git_proxy(http_proxy: str = "", https_proxy: str = "") -> str:
        """设置 Git 代理。

        Args:
            http_proxy: HTTP 代理地址
            https_proxy: HTTPS 代理地址，留空则与 http_proxy 相同
        """
        try:
            from entities.system.git_service import set_proxy
            ok, msg = set_proxy(http_proxy=http_proxy, https_proxy=https_proxy or http_proxy)
            return json.dumps({"ok": ok, "message": msg}, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="设置 Git 代理")

    @tool(name="unset_git_proxy", group="environment")
    def unset_git_proxy() -> str:
        """清除 Git 的 HTTP 和 HTTPS 代理配置。"""
        try:
            from entities.system.git_service import unset_proxy
            ok, msg = unset_proxy()
            return json.dumps({"ok": ok, "message": msg}, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="清除 Git 代理")

    @tool(name="test_github_connection", group="environment")
    def test_github_connection() -> str:
        """测试当前网络到 GitHub 的连通性。"""
        try:
            from entities.system.git_service import test_github_connectivity
            return json.dumps(test_github_connectivity(), ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="测试 GitHub 连通性")


# ── 日志查询 ─────────────────────────────────────────────────────────

@tool(name="query_logs", group="environment")
def query_logs(keyword: str = "", tag: str = "", level: str = "", limit: int = 20) -> str:
    """查询系统近期日志（内存缓冲区）。可按关键词、标签、级别过滤。

    Args:
        keyword: 日志内容关键词过滤
        tag: 标签过滤（如 mind、media、llm）
        level: 级别过滤（DEBUG/INFO/WARNING/ERROR）
        limit: 返回条数上限，默认 20
    """
    try:
        from core.log import query_log_buffer
        logs = query_log_buffer(
            level=level or None,
            tag=tag or None,
            keyword=keyword or None,
            limit=limit,
        )
        return json.dumps({"count": len(logs), "logs": logs}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查询日志")


# ── 上下文窗口 ───────────────────────────────────────────────────────

@tool(name="get_context_remaining", group="environment")
def get_context_remaining() -> str:
    """查询当前上下文窗口的剩余 token（无参数）。

    长任务读取大文件前自查。优先使用当前执行最近一次模型输入 token，供应商
    未报告时使用估算值；后台任务与主会话分别计量。
    """
    try:
        usage = get_context_usage()
        window = usage.context_window if usage is not None else 0
        if not window or window <= 0:
            return json.dumps({"tokens_left": None,
                               "message": "当前模型的上下文窗口大小未知。"},
                              ensure_ascii=False)
        used = usage.tokens_used if usage is not None else 0
        left = max(0, window - int(used))
        return json.dumps({
            "tokens_left": left,
            "tokens_used": int(used),
            "context_window": window,
            "message": f"当前上下文窗口剩余约 {left} 个 token。",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查询上下文剩余")


@tool(name="list_provider_keys", group="environment", tags=["core"], concurrency_safe=True)
def list_provider_keys(domain: str = "") -> str:
    """列出组件凭据（外部平台 API Key）的配置状态（值脱敏，只显示前4后4位）。

    域过滤可选 sound / vision 等；组件不可用多半是凭据未配置，经本工具
    查看后可用 set_provider_key 补齐。

    Args:
        domain: 可选域过滤（如 sound），留空列全部
    """
    try:
        from entities._sdk import list_provider_keys as _list
        return json.dumps({"providers": _list(domain.strip())}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出组件凭据")


@tool(name="set_provider_key", group="environment", tags=["core"])
def set_provider_key(provider: str, api_key: str = "", field: str = "api_key", value: str = "") -> str:
    """配置一个组件凭据（如 minimax / minimax_coding_plan / dashscope 的 API Key）。

    配好即刻生效（组件由不可用转为可用）。可选 list_provider_keys 查看
    可用条目、归属与字段。editor 非空的授权由所属模块专属入口完成，不写入通用字段。

    Args:
        provider: 提供者标识（list_provider_keys 里的 name）
        api_key: 要写入的 Key（field 为 api_key 时的简写）
        field: 凭据字段名（默认 api_key；附加字段如 api_host 用 value 传）
        value: 要写入的字段值（field 非 api_key 时使用）
    """
    if not provider.strip():
        return error_from_exception(ValueError("未提供 provider"), action="配置组件凭据")
    real_value = api_key.strip() if field == "api_key" and api_key.strip() else value.strip()
    try:
        from entities._sdk import set_provider_key as _set
        _set(provider.strip(), field.strip() or "api_key", real_value)
        return json.dumps({
            "ok": True, "provider": provider.strip(),
            "field": field.strip() or "api_key",
            "cleared": not real_value,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"配置组件凭据 {provider}")
