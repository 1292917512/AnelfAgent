"""judgment 配置注册（统一配置面，AI 经 get/update_entity_config 热调）。"""
from __future__ import annotations

from agent.llm.reasoning import effort_field
from core.config import register_configs_safe

_JUDGMENT_CONFIGS = {
    "judgment/core": {
        "judgment_enabled": {
            "description": "是否启用判断能力（关闭后 judge 工具从目录隐藏，引擎调用直接拒绝）",
            "default": True,
        },
        "judgment_timeout": {
            "description": "单次判断的总等待预算，原生候选与普通模型回退共用，不按模型数量叠加",
            "default": 30.0,
            "value_type": "range",
            "min": 5.0,
            "max": 120.0,
            "unit": "秒",
        },
        "judgment_fallback_enabled": {
            "description": "未配置原生判断服务、原生通道失败或写入去重所需答案不确定时，是否允许普通聊天模型完成判断。",
            "default": True,
        },
        "judgment_gate_enabled": {
            "description": "用选定的判断模型预判自动深探与技能评审是否必要；未配置、失败或不确定时照常执行，不调用普通模型回退",
            "default": True,
        },
        "judgment_gate_timeout": {
            "description": "自动回复审核、可选工作与工具恢复判断的等待预算；到期正文不自动投递，可选工作照常，工具恢复沿用守卫规则，不扩大前台等待",
            "default": 5.0, "min": 0.1, "max": 30.0, "unit": "秒", "advanced": True,
        },
        "judgment_evidence_max_chars": {
            "description": "自动判断的会话证据共享预算；优先保留当前请求、归属标签和执行事实，不注入完整对话",
            "default": 3000, "min": 600, "max": 12000, "unit": "字符", "advanced": True,
        },
        "judgment_auto_max_chars": {
            "description": "自动审核与可选工作预判的事实总预算；超限不调用模型，正文不自动投递，可选工作照常执行。不限制显式 judge 或 SDK 输入",
            "default": 8000, "min": 2000, "max": 32000, "unit": "字符", "advanced": True,
        },
        "judgment_connect_timeout": {
            "description": "判断推理请求建立连接的等待上限，仍受本次判断总预算约束",
            "default": 2.0, "min": 0.1, "max": 10.0, "unit": "秒", "advanced": True,
        },
        "judgment_probe_timeout": {
            "description": "手动及后台 HEAD 连通检查的总等待上限，包含代理握手与响应头；不调用模型，不改变前台判断预算",
            "default": 5.0, "min": 0.1, "max": 30.0, "unit": "秒", "advanced": True,
        },
        "judgment_recheck_seconds": {
            "description": "候选模型不可达时的后台连通复查间隔，仅用 HEAD。限流优先遵守服务端等待时间，期满由下一次实际判断确认恢复",
            "default": 300.0, "min": 30.0, "max": 3600.0, "unit": "秒",
        },
        "judgment_delivery_confidence": {
            "description": "自动回复放行置信阈值；只有适合投递与当前用户有效回复类别均达到此置信度才补投，不可用或不确定不自动投递",
            "default": 0.8, "min": 0.5, "max": 1.0, "advanced": True,
        },
        "judgment_gate_skip_threshold": {
            "description": "必要概率不高于此值，且无需执行的依据概率不低于 1−此值，才跳过可选工作",
            "default": 0.1, "min": 0.0, "max": 0.49, "advanced": True,
        },
        "judgment_recall_confidence": {
            "description": "对话补充召回的接纳置信度：每条候选被判定有用的概率达到此值才采用；无判断服务时沿用本地匹配，不影响主动召回",
            "default": 0.8, "min": 0.5, "max": 1.0, "advanced": True,
        },
        "judgment_slow_seconds": {
            "description": "判断模型响应偏慢警告阈值；达到此值才提示，计入网络耗时，独立于请求超时预算",
            "default": 3.0, "min": 0.1, "max": 30.0, "unit": "秒", "advanced": True,
        },
        "judgment_fallback_model": {
            "description": "回退判断专用模型 ID（留空走默认聊天模型链；判断是轻量任务，建议小快模型）",
            "default": "", "value_type": "model",
        },
        "judgment_fallback_effort": {
            **effort_field(model_key="judgment_fallback_model"),
            "description": "回退判断的思考档位（模型不支持思考时自动忽略）",
            "default": "low",
            "advanced": True,
        },
        "judgment_context_messages": {
            "description": "judge context_mode=conversation 时注入的当前会话最近消息条数",
            "default": 6,
            "value_type": "range",
            "min": 1,
            "max": 50,
            "unit": "条",
        },
        "judgment_context_max_chars": {
            "description": "conversation 档注入上下文的字符护栏（超出从最早的消息截断，保留最新）",
            "default": 4000,
            "advanced": True,
            "unit": "字符",
        },
        "judgment_full_max_chars": {
            "description": "full 档注入上下文的字符护栏（窗口全量消息 + 折叠摘要共用）",
            "default": 20000,
            "advanced": True,
            "unit": "字符",
        },
    },
}

register_configs_safe(_JUDGMENT_CONFIGS)
