"""脚本工具的前台执行与显式后台受理。

模型可见：可点名查询子工具声明，后台模式交回任务 ID，失败保留子调用回执。
Token 影响：后台受理约百个 token，成功脚本不注入完整工具目录。
缓存影响：工具声明固定，执行状态只进工具结果。
"""

from core.config import get_config_bool
from core.tool_errors import ErrorCause, tool_error
from entities._sdk import submit_background_tool, tool

_SLEEP_BRIEF = (
    "Python 脚本内用 tools.<工具名>(参数=值) 同步调用其他工具，支持循环/条件/异常处理，"
    "支持 run_in_background，成功返回打印输出"
)


@tool(
    name="run_python",
    group="code",
    allow_sleep=True,
    sleep_brief=_SLEEP_BRIEF,
    timeout=660,  # 工具自身超时 = 脚本超时上限 600s + 进程启动/收尾余量
    description="运行 Python 脚本编排其他工具：脚本内用 tools.<工具名>(参数名=值) 同步调用"
    "（循环/条件/try-except 均可），每次调用仍过审批门。tools.list('工具名') 查参数 JSON。"
    "子调用返回字符串，失败抛 ToolError，已完成的操作不会回滚。成功打印所需结论。"
    "长任务可 run_in_background=true，稍后复查可用 schedule_reply，避免前台 sleep。"
    "适合 3 步以上的批量文件处理、多步流水线、反复试探的任务；"
    "不调用工具的纯计算用 python_exec 更直接，单次调用直接调对应工具。",
)
async def run_python(code: str, timeout: int = 0, run_in_background: bool = False) -> str:
    """运行 Python 脚本编排其他工具。

    Args:
        code: 脚本源码。全局对象 tools 是工具代理：result = tools.read_file(path="...")
              同步返回工具结果（字符串），失败抛 ToolError（可 try/except 捕获继续）；
              tools.list() 返回工具目录，tools.list('工具名') 查询实时参数声明。用 print 输出结论。
              脚本不能回复用户（send_message 等输出/编排/交互工具在脚本内不可用）。
        timeout: 超时秒数（0=默认 120，上限 600）
        run_in_background: true 返回任务 ID 并由原会话接收结果，执行时限仍生效
    """
    if not get_config_bool("codebox_enabled", True):
        return tool_error(
            "代码编排已禁用（codebox_enabled=false）",
            cause=ErrorCause.CONFIG,
            hint="在配置 entity/codebox 中开启后重试",
        )
    from .sandbox import run_script
    if run_in_background:
        if not code.strip():
            return tool_error("脚本为空", cause=ErrorCause.PARAM, outcome="not_started")
        return submit_background_tool("codebox", "Python 脚本", lambda: run_script(code, timeout=timeout))
    return await run_script(code, timeout=timeout)
