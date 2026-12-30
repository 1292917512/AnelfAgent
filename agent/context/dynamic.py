"""动态执行提示的文本呈现；不读取或修改思维状态。

模型可见：实时状态、已读定向来信的等待时长、发送事实和输出要求。补交总结时只提示提交正文。
Token：首次反馈前在投递状态补充约三十 token，无额外模型调用。
缓存：只补充每轮动态尾部，不修改稳定前缀。
"""


from __future__ import annotations

from agent.channel.delivery import DeliveryStatus, delivery_tags
from core.config import get_config_bool

_PROMPT_REPLY_GUIDE = (
    "[输出契约]\n"
    "1. 围绕当前目标，把用户的补充、已有进展和实际结果放在一起判断，按最新纠正调整行动。"
    "由你决定下一步，连贯回应同一件事，无需逐条作答。需要查证或执行时调用工具。\n"
    "2. 给用户的答复使用 send_message 显式投递；跨会话和媒体用对应发送工具。"
    "发送工具不经过正文自动审核，也不结束执行；工具结果与未投递正文仅内部可见。"
    "以目标会话的发送回执确认送达，不要以普通正文代替发送。\n"
    "3. 已回复、无需回复或内部处理完成时直接调用 end_reply；结束备注和同批正文不投递。"
    "一次性最终答复可同批先 send_message 后 end_reply，系统等待发送确认后收束；发送失败或未知时继续处理。"
    "不要重复已送达的答复；任务闭环、其他会话投递回执、内部记账、自我指令与推理不作为对用户的正文。"
    "答复围绕当前用户的话题与需求；用户要求时可以提供执行详情，无需告知的内部总结写结束备注。"
)


_PROMPT_REFLECT_OUTPUT_DISCIPLINE = (
    "[输出纪律] 你必须严格遵守：\n"
    "1. 需要执行动作时调用本轮提供的工具。所需工具无法发现或激活时，报告工具名和未执行事项，"
    "禁止用文字或占位 shell 命令模拟调用。\n"
    "2. 没有默认投递会话，普通正文只留在内部执行上下文，不会自动发送或记为用户已收到\n"
)


def format_delivery_status(
    scope: str, delivery_status: DeliveryStatus, *, output_sent: bool,
    auto_reply_blocked: bool, auto_reply_eligible: bool, wait_seconds: int = 0,
) -> str:
    """当前会话的发送事实与尚未投递的正文状态。"""
    prefix = "[投递状态] " + delivery_tags("channel", delivery_status, scope)
    if output_sent and delivery_status == "sent" and auto_reply_blocked:
        return (prefix + "频道已确认本会话最近一次发送，无需为此再查历史。"
                "对照用户请求，已完整答复就直接 end_reply，仍有未完成的部分可继续。")
    status = "当前会话已有成功发送回执。" if output_sent else "当前会话尚无成功发送回执。"
    if delivery_status == "sent" and not output_sent:
        status = "仅进度消息已送达，最终答复尚未确认。"
    elif delivery_status == "accepted":
        status += "平台已受理，等待正式回执，避免重复提交。"
    elif delivery_status == "unknown":
        status += "最近一次发送结果未知，重发前先核对目标会话。"
    elif delivery_status == "failed":
        status += "最近一次发送失败，请根据该次错误判断如何处理。"
    if wait_seconds and not output_sent and delivery_status != "sent":
        status += f"距尚无确认反馈的最早定向来信约 {wait_seconds} 秒（含排队）。"
        if delivery_status in {"pending", "skipped"}:
            status += "结合进展决定是否先回应，耗时操作可酌情选用后台执行。"
    if auto_reply_blocked:
        return prefix + status
    if auto_reply_eligible:
        interim = "开启" if get_config_bool("send_interim_text", False) else "关闭"
        final = "开启" if get_config_bool("send_final_text", True) else "关闭"
        status += (f"系统正文兜底：中间{interim}、最终{final}；仅 Jev 明确确认应发给当前用户才补投，审核不确定或不可用不投递。"
                   "需要回复时用 send_message，不能依赖正文兜底。")
    else:
        status += "本轮由内部事件触发，不自动投递；需要通知用户时显式使用 send_message。"
    return prefix + status


def append_execution_status(
    message: dict, *, background: str, reply: bool,
    delivery: str = "", output_blocked: bool = False,
    require_output: bool = False, summary_only: bool = False,
) -> None:
    """按后台状态、发送事实、输出纪律的顺序补充动态执行块。"""
    if background:
        message["content"] += "\n" + background
    if reply:
        message["content"] += "\n" + delivery + "\n" + _PROMPT_REPLY_GUIDE
        return
    if summary_only:
        message["content"] += (
            "\n[输出纪律] 仅根据已有证据按任务约定输出最终正文。本轮不调用任何工具。"
        )
        return
    finish = (
        "结束时按任务约定输出最终正文并调用 end_reply。reason 仅为内部备注，不能代替正文。"
        if require_output else "完成分析后调用 end_reply 结束本轮反思"
    )
    message["content"] += "\n" + _PROMPT_REFLECT_OUTPUT_DISCIPLINE + "3. " + finish
    message["content"] += "\n" + delivery_tags("internal", "pending") + (
        "本次任务明确禁用对外发送。" if output_blocked else
        "需要对外通知时可以显式调用 send_message，必须指定已核实的频道与会话并核对回执；"
        "跨频道消息只是感知，不会改变本轮的投递目标。"
    )
