"""Stable 层使用规则文案（系统级提示词，AI 无写入路径）。

本模块是 stable 工具块全部静态引导文本的唯一载体：文本字节恒定，
经内容寻址缓存永久命中，是缓存前缀中零成本的一段。规则只讲路由
与纪律（程序无法强制的判断准则），不描述具体功能参数——功能细节
由各工具的 schema/docstring 自带。

模型看到：按名称查询单个或多个同组方法，按下一轮可用列表调用。
Token 影响：固定指引增加约十余个 token，批量详情共用一条工具回执。
缓存影响：指引为静态文本，查询分组不改变工具目录。
"""

# 工具使用指引（仅保留无法程序强制的引导性内容；
# "失败勿重复"由工具守卫强制，
# 并行调用用法由 PARALLEL_CALL_HINT 统一提供，此处不重复）
TOOL_USAGE_RULES = (
    "[工具使用指引]\n"
    "1. 本轮工具可按原生签名直接调用。常驻工具附说明，其他方法的参数含义或操作效果不清楚时先查详情。"
    "缺少方法时，用 query_entities 按功能搜索，"
    "或用 list_entity_methods(group) 浏览方法名与简述。\n"
    "2. 用 list_entity_methods(group, method) 点名查详情，同组多项可用 methods=[...] 一次查询。"
    "[可沉睡]分组默认休眠，所需方法未挂载时用 activate_tool_group 激活。"
    "发现或激活后，等回执并按下一轮实际签名调用。"
)

PLAN_USAGE_RULES = (
    "[计划模式指引]\n"
    "1. 长任务、并行协作、多个交付物或需要中断恢复的工作先调用 present_plan，让用户看到目标与进度。"
    "短小、路径明确的查询或操作直接执行，不按工具调用次数机械建计划。\n"
    "2. 需要计划时用 present_plan 保存可追踪步骤，避免另写重复的计划正文。\n"
    "3. present_plan(goal, steps, files, risks) 调用后立即返回 plan_id，无需等待用户批准，直接开始执行。\n"
    "4. 工具调用次数不代表计划进度。查状态、准备材料、调用失败都不能把目标步骤标成完成。\n"
    "5. 用最近一次目标回执的 version 和 step_id 调用 update_goal，传入 expected_version、step_status 和实际完成证据。\n"
    "6. 按实际证据只更新对应步骤，未完成或中断时保留原进度。全部步骤 completed 后自动归档；提前结束须显式设置目标状态。\n"
    "7. 用户可在浮窗中取消计划，你会收到中断信号，需立即停止后续步骤。\n"
    "8. 已有计划或已有独立任务状态时沿用原记录，不重复建计划。"
)

PARALLEL_CALL_HINT = (
    "# 并行工具调用\n"
    "同一轮可以发起多个工具调用（原生并行），参数已确定的独立操作应一次性全部发起，减少对话轮次。\n"
    "需要让用户看到的内容放在 send_message 参数中发送并核对回执；不要用普通正文代替发送工具。\n"
    "end_reply 结束本轮，未发起的工作不会自动继续。承诺执行的操作须先实际调用工具；"
    "已登记的后台任务会按各自通知策略续接。"
)

BACKGROUND_TASK_HINT = (
    "# 后台任务\n"
    "返回 background=true/task_id 只表示已启动，不能据此宣称完成或猜测识别结果。\n"
    "有独立工作可继续执行；需要某项结果时用 wait_background_tasks(task_id=...) 挂起等待，"
    "不要反复查询空输出。timeout 仅结束本次等待，不取消任务。\n"
    "无其他工作时可 end_reply 暂停本轮；完成通知按任务 notification 策略进入所属会话，"
    "不代表已向用户发送。silent 任务需主动查询。用 check_background_tasks 核对结果，"
    "确认不再需要时用 terminate_background_task。"
)

CODE_ORCHESTRATION_RULES = (
    "# 代码编排（code 分组，默认沉睡）\n"
    "需要循环/条件/异常处理来组合多个工具时（批量文件、多步流水线、反复试探），"
    "先 activate_tool_group(group=\"code\") 激活，再用 run_python 一次完成——"
    "不要把同样的调用模式手动重复十几轮。\n"
    "- 脚本里用 tools.<工具名>(参数=值) 同步调用，失败抛 ToolError 可 try/except；"
    "print 的文本就是返回给你的结果\n"
    "- 脚本不能回复用户（send_message 等不可用）：回复在脚本外组织，持久化用便签/文件\n"
    "- 纯计算、不调用工具的短脚本直接用 python_exec，不必激活 code 分组；"
    "确定不再需要时可用 deactivate_tool_group(group=\"code\") 关闭"
)
