"""SSH 远程管理实体工具 — 连接管理、命令执行、文件传输。

整组为可沉睡分组：默认仅目录展示 brief，AI 调用 activate_tool_group 唤醒后
完整 schema 注入工具列表，激活轮数耗尽自动回到沉睡。
所有操作类工具的 name 参数缺省时使用默认连接（ssh_set_default 可随时切换），
实现"一条指令直达"的使用体验。

Model Experience:
- 模型看到：目标不可达时建连前的 TCP 探测秒级失败并精确归因（域名解析
  失败/端口未开放/主机不可达/认证失败/握手超时）；命令执行中断开时立即
  收到结构化错误（cause=network + connection/elapsed_ms 上下文）。SFTP 分辨远端路径、权限与连接错误。
  ssh_add 只新增连接，密码与私钥二选一，重名时提示换名或在面板编辑。Web 面板导入的私钥不进入模型上下文。
- token 影响：激活时认证与重名说明约数十 token，直接传入私钥时工具调用另计正文长度。
- 缓存影响：沿用按需激活的工具声明和动态工具结果，静态前缀不变。
"""

from __future__ import annotations

import json

import asyncssh

from core.sanitizer import sanitize_text
from core.tool_arguments import argument_error
from entities._command import expected_codes
from entities._sdk import (
    ErrorCause,
    ProxyMode,
    error_from_exception,
    get_current_scope,
    submit_background_tool,
    tool,
    tool_error,
)
from entities._terminal import Action, Target, command_permission, terminal_tool

from .key_store import KeyStorageError
from .manager import SshCommandInterrupted, get_ssh_manager
from .ops_state import track_ssh_op
from .store import get_ssh_store

# 分组沉睡简介：目录中展示 [沉睡] 标记，AI 按需 activate_tool_group 唤醒
_SLEEP_BRIEF = "SSH 远程管理（连接管理 / 命令执行 / 文件传输）"


def _conn_error(exc: Exception, action: str) -> str:
    """区分建连认证失败、远端 SFTP 响应和本地文件异常。"""
    if isinstance(exc, KeyStorageError):
        return tool_error(str(exc), cause=ErrorCause.STATE, retryable=False)
    if isinstance(exc, PermissionError) and isinstance(exc.__cause__, asyncssh.PermissionDenied):
        return tool_error(
            str(exc), cause=ErrorCause.PERMISSION, retryable=False,
            hint="检查用户名/密码/私钥口令是否正确（密码支持 ${ENV_VAR} 环境变量引用）",
        )
    if isinstance(exc, (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath)):
        return tool_error(
            f"{action}失败：远端文件或父目录不存在", cause=ErrorCause.NOT_FOUND,
            retryable=False, hint="核对远端路径及父目录是否存在。",
        )
    if isinstance(exc, (asyncssh.SFTPPermissionDenied, asyncssh.SFTPWriteProtect)):
        return tool_error(f"{action}失败：远端路径无操作权限", cause=ErrorCause.PERMISSION, retryable=False)
    if isinstance(exc, (asyncssh.SFTPConnectionLost, asyncssh.SFTPNoConnection, asyncssh.ConnectionLost)):
        return error_from_exception(ConnectionError(str(exc)), action=action)
    if isinstance(exc, asyncssh.SFTPError):
        return tool_error(
            f"{action}失败（{type(exc).__name__}）：{sanitize_text(str(exc))[:240] or '文件传输未完成'}",
            cause=ErrorCause.STATE,
            retryable=False, hint="检查文件状态与目标空间，上传中断时先核对远端内容。",
        )
    return error_from_exception(exc, action=action)


def _ai_enabled() -> bool:
    """AI 工具总开关（实体配置 ssh_ai_enabled）。"""
    from core.config import get_config_bool
    return get_config_bool("ssh_ai_enabled", True)


def _gate() -> str:
    """开关关闭时返回统一错误，否则返回空串。"""
    if not _ai_enabled():
        return tool_error(
            "SSH 工具已在实体配置中禁用",
            cause=ErrorCause.STATE,
            retryable=False,
            hint="如需使用，请在实体详情页配置中开启 ssh_ai_enabled",
        )
    return ""


async def authorize_terminal(target: Target, command: str | None) -> str:
    """每次输入按绑定的主机与路由复核 SSH 开关及命令权限。"""
    return _gate() or await command_permission(
        "ssh_exec", "login shell" if command is None else command,
        name=target.name, proxy_mode=target.route, raw=True,
    )


@tool(name="ssh_terminal", group="ssh", timeout=90, allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
async def ssh_terminal(action: Action, terminal_id: str = "", command: str = "", name: str = "",
                       proxy_mode: ProxyMode | None = None, wait_ms: int = 500, max_chars: int = 4000) -> str:
    """在已配置主机上打开持续的 SSH 终端，适用于需要保留环境或回答提示的操作。

    每次输入一行，不要输入凭据。送达不等于执行完成，先读回结果。断线后不会自动重连或重放。
    关闭只释放通道，不能证明远程任务已终止。单条非交互命令用 ssh_exec。

    Args:
        action: open 打开，send 输入，read 读取新增输出，interrupt 发送 Ctrl+C，close 关闭，list 列出
        terminal_id: 除 open/list 外必填，使用本会话返回的终端标识
        command: open 可带首行，send 自动回车，空串只按回车
        name: 仅 open 指定连接，省略用默认连接
        proxy_mode: 仅 open 指定路由，省略跟随 SSH 配置
        wait_ms: 最多等待新输出的毫秒数，0~10000
        max_chars: 本次最多取回的字符数，1~16000
    """
    if action != "close" and (error := _gate()):
        return error
    try:
        target = None
        if action == "open":
            target = Target(get_ssh_manager().resolve_name(name), route=proxy_mode)
        elif name or proxy_mode is not None:
            return tool_error("只能在打开终端时指定主机和路由", cause=ErrorCause.PARAM)
        return await terminal_tool("ssh_terminal", action, terminal_id, command, wait_ms, max_chars, target)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM)
    except Exception as exc:
        return _conn_error(exc, action="打开 SSH 终端")


@tool(name="ssh_list", group="ssh", concurrency_safe=True,
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
def ssh_list() -> str:
    """列出所有 SSH 连接及实时状态，auto_connect 表示下次启动时会尝试恢复。

    花名册已常态注入上下文 [SSH 远程连接]，本工具提供完整 JSON 明细
    （连接时间/最近使用时间等）。
    """
    if error := _gate():
        return error
    try:
        return json.dumps({
            "default": get_ssh_store().get_default_name(),
            "connections": get_ssh_manager().list_statuses(),
        }, ensure_ascii=False)
    except KeyStorageError as exc:
        return _conn_error(exc, action="SSH 列出连接")


@tool(name="ssh_exec", group="ssh", timeout=300,
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
async def ssh_exec(command: str, name: str = "", timeout: int = 0, work_dir: str = "",
                   proxy_mode: ProxyMode | None = None, raw: bool = False, run_in_background: bool = False,
                   expected_exit_codes: list[int] | None = None) -> str:
    """在 SSH 连接上执行命令，返回结构化结果（exit_code/stdout/stderr/work_dir）。

    环境感知：可用连接、登录用户@主机、缺省执行目标与在线连接的当前远程
    目录实时注入上下文 [SSH 远程连接]，调用前优先参考而非猜测连接名与
    远端路径。

    连接未建立时自动建连；目标不可达时 TCP 探测秒级失败并返回精确原因；
    命令开始前连接失效会自动重连重试一次；命令执行中连接断开（对端
    关机/重启/网络中断）则立即返回错误，命令可能已在远端启动，
    是否重跑由你判断。

    开启 ssh_work_dir_tracking 时，捕获的远程目录用于同一工作会话的后续命令；结果中的
    work_dir 是已确认目录，requested_work_dir 是本次请求的起点。关闭跟踪
    或捕获失败时，不把请求目录当作实际目录；下次从登录起点重新执行。

    每次调用都是远端默认 shell 的新非交互会话，标准输入关闭。需持续交互时用 ssh_terminal。长输出仅保留首尾，
    超时保留已收到的部分，结果未知时先核实远程状态。export、别名、
    虚拟环境激活不跨调用保留，需要在同一条命令中设置。login_user 是 SSH
    登录身份，不代表 sudo 权限；系统与 shell 未确认时先用只读命令核实。
    ok 表示退出码符合预期，复合命令结合 stdout/stderr 核对各步，避免整条重跑。

    Args:
        command: 要执行的 shell 命令
        name: 连接名称，缺省使用默认连接
        timeout: 命令超时秒数，缺省使用实体配置的默认值（60秒）
        work_dir: 远程工作目录（可选，先 cd 再执行，并对后续命令生效）
        proxy_mode: 单次网络策略 direct/system/proxy；省略跟随 ssh_proxy_mode（默认直连）
        raw: 原样交给远端登录 shell（如 CMD、PowerShell），本次不附加 POSIX 语法、不读写跟踪目录，与 work_dir 互斥
        run_in_background: 长任务可设 true 返回任务 ID，仍遵守命令超时，按会话通知结果
        expected_exit_codes: 查询命令明确允许的额外退出码（0 到 255 的整数数组，默认仅 0），保留实际值
    """
    if error := _gate():
        return error
    if not command.strip():
        return argument_error("命令不能为空")
    if raw and work_dir.strip():
        return argument_error("原样执行不能同时指定 work_dir，请用远端 shell 语法在命令中选择目录")
    if timeout < 0:
        return argument_error("命令超时秒数不能为负数")
    try:
        expected = expected_codes(expected_exit_codes)
        target = name.strip() or get_ssh_manager().resolve_name(name)
    except KeyStorageError as exc:
        return _conn_error(exc, action="SSH 获取默认连接")
    except ValueError as exc:
        return argument_error(str(exc))

    async def execute() -> str:
        return await _execute_command(command, target, timeout, work_dir, proxy_mode, raw, expected)

    if run_in_background:
        return submit_background_tool("ssh", f"SSH 命令（{target}）", execute)
    return await execute()


@track_ssh_op("command", operation="ssh_exec")
async def _execute_command(
    command: str, name: str, timeout: int, work_dir: str, proxy_mode: ProxyMode | None,
    raw: bool, expected: tuple[int, ...],
) -> str:
    """跟踪一次实际执行，前台与后台共用同一目标和错误语义。"""
    try:
        result = await get_ssh_manager().execute(
            command, name=name, timeout=float(timeout), work_dir=work_dir, proxy_mode=proxy_mode, raw=raw,
            expected=expected,
        )
        return json.dumps(result, ensure_ascii=False)
    except SshCommandInterrupted as e:
        return tool_error(
            str(e), cause=ErrorCause.NETWORK, retryable=False, outcome="unknown",
            hint="命令可能已在远端启动：关机/重启场景这通常就是预期结果；"
                 "重跑前请先确认命令幂等或检查目标当前状态",
            connection=e.connection, elapsed_ms=e.elapsed_ms, stdout=e.stdout, stderr=e.stderr, truncated=e.truncated,
        )
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)
    except Exception as e:
        return _conn_error(e, action=f"SSH 执行命令 [{command[:50]}]")


@tool(name="ssh_upload", group="ssh", timeout=600,
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op("local_path", "remote_path")
async def ssh_upload(local_path: str, remote_path: str, name: str = "", proxy_mode: ProxyMode | None = None) -> str:
    """上传本地文件到远程服务器（SFTP）。

    Args:
        local_path: 本地文件路径
        remote_path: 远程目标路径（含文件名）
        name: 连接名称，缺省使用默认连接
        proxy_mode: 单次网络策略 direct/system/proxy；省略跟随 ssh_proxy_mode（默认直连）
    """
    if error := _gate():
        return error
    try:
        result = await get_ssh_manager().upload(local_path, remote_path, name=name, proxy_mode=proxy_mode)
        return json.dumps(result, ensure_ascii=False)
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)
    except Exception as e:
        return _conn_error(e, action="SSH 上传文件")


@tool(name="ssh_download", group="ssh", timeout=600,
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op("remote_path", "local_path")
async def ssh_download(remote_path: str, local_path: str, name: str = "", proxy_mode: ProxyMode | None = None) -> str:
    """下载远程文件到本地（SFTP）。

    Args:
        remote_path: 远程文件路径
        local_path: 本地保存路径（含文件名）
        name: 连接名称，缺省使用默认连接
        proxy_mode: 单次网络策略 direct/system/proxy；省略跟随 ssh_proxy_mode（默认直连）
    """
    if error := _gate():
        return error
    try:
        result = await get_ssh_manager().download(remote_path, local_path, name=name, proxy_mode=proxy_mode)
        return json.dumps(result, ensure_ascii=False)
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)
    except Exception as e:
        return _conn_error(e, action="SSH 下载文件")


@tool(name="ssh_connect", group="ssh", timeout=60,
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op()
async def ssh_connect(name: str = "", proxy_mode: ProxyMode | None = None) -> str:
    """建立 SSH 连接（连接池复用，已连接时直接返回）。连接成功后重启自动恢复，主动断开可取消。

    建连前先做秒级 TCP 探测，失败立即返回精确原因（域名解析失败 /
    端口未开放 / 主机不可达 / 认证失败 / 握手超时），不会长时间阻塞，
    因此本工具也可当作连通性检查使用。

    Args:
        name: 连接名称，缺省使用默认连接
        proxy_mode: 单次网络策略 direct/system/proxy；省略跟随 ssh_proxy_mode（默认直连）
    """
    if error := _gate():
        return error
    manager = get_ssh_manager()
    try:
        target = manager.resolve_name(name)
        snapshot = await manager.connect(target, proxy_mode=proxy_mode)
        return json.dumps({"ok": True, "connection": snapshot}, ensure_ascii=False)
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)
    except Exception as e:
        return _conn_error(e, action="SSH 连接")


@tool(name="ssh_disconnect", group="ssh",
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op()
async def ssh_disconnect(name: str = "") -> str:
    """断开 SSH 连接并取消启动时自动恢复，主机已离线时也可取消。

    Args:
        name: 连接名称，缺省使用默认连接
    """
    if error := _gate():
        return error
    manager = get_ssh_manager()
    try:
        target = manager.resolve_name(name)
        await manager.disconnect(target)
        return json.dumps({"ok": True, "disconnected": target}, ensure_ascii=False)
    except KeyStorageError as exc:
        return _conn_error(exc, action="SSH 断开连接")
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)


@tool(name="ssh_set_default", group="ssh",
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op("name")
async def ssh_set_default(name: str) -> str:
    """切换默认 SSH 连接（后续 ssh_exec 等工具缺省 name 时使用该连接）。

    Args:
        name: 要设为默认的连接名称（须已存在，可用 ssh_list 查看）
    """
    if error := _gate():
        return error
    try:
        await get_ssh_store().set_default(name)
        return json.dumps({"ok": True, "default": name}, ensure_ascii=False)
    except KeyStorageError as exc:
        return _conn_error(exc, action="SSH 设置默认连接")
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.NOT_FOUND)


@tool(name="ssh_add", group="ssh",
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op("name")
async def ssh_add(
    name: str,
    host: str,
    username: str,
    password: str = "",
    port: int = 22,
    key_path: str = "",
    passphrase: str = "",
    description: str = "",
    private_key: str = "",
) -> str:
    """新增 SSH 连接，重名不会覆盖。密码、私钥路径、私钥内容三选一。

    Args:
        name: 连接名称（唯一标识，建议简短易记，如 prod-web）
        host: 主机地址（IP 或域名）
        username: 登录用户名
        password: 登录密码（支持 ${ENV_VAR} 环境变量引用，避免明文存储）
        port: 端口号，默认 22
        key_path: Agent 所在机器的私钥文件路径
        passphrase: 私钥口令（可选，支持 ${ENV_VAR} 引用）
        description: 连接用途描述（可选）
        private_key: OpenSSH 或 PEM 私钥全文。建议用户在 Web 面板粘贴或上传，避免在对话中传递私钥
    """
    if error := _gate():
        return error
    scope = get_current_scope()
    try:
        entry = await get_ssh_manager().save_profile({
            "name": name, "host": host, "port": port, "username": username,
            "password": password, "key_path": key_path, "private_key": private_key,
            "passphrase": passphrase, "description": description,
        })
        from core.log import log
        log(f"SSH 连接已添加: {name} ({username}@{host}:{port}) scope={scope}", tag="SSH")
        return json.dumps({
            "ok": True,
            "connection": {k: entry[k] for k in (
                "name", "host", "port", "username", "key_path", "description", "created_at", "updated_at",
            )},
            "hint": "配置已保存，使用 ssh_connect 建立连接",
        }, ensure_ascii=False)
    except FileExistsError as e:
        return tool_error(str(e), cause=ErrorCause.STATE, retryable=False,
                          hint="请换用其他连接名，或在 SSH 面板编辑已有连接")
    except ValueError as e:
        return tool_error(str(e), cause=ErrorCause.PARAM)
    except Exception as e:
        return _conn_error(e, action="SSH 添加连接")


@tool(name="ssh_remove", group="ssh",
      allow_sleep=True, sleep_brief=_SLEEP_BRIEF)
@track_ssh_op("name")
async def ssh_remove(name: str) -> str:
    """删除 SSH 连接配置（同时断开对应连接）。

    Args:
        name: 要删除的连接名称
    """
    if error := _gate():
        return error
    try:
        removed = await get_ssh_manager().remove_profile(name)
        if not removed:
            return tool_error(f"连接不存在: {name}", cause=ErrorCause.NOT_FOUND)
        return json.dumps({"ok": True, "removed": name}, ensure_ascii=False)
    except Exception as e:
        return _conn_error(e, action="SSH 删除连接")
