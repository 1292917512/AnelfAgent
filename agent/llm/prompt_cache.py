"""供应商提示词缓存断点。

模型可见：原始文本、工具与消息顺序不变，声明支持的端点在发送副本上接收缓存标记。
Token 影响：不增加提示正文，显式缓存可能产生首写费用。
缓存影响：兼容 Chat Completions 只标记合并后的系统前缀，Anthropic 使用分层断点。

架构纪律：

- Anthropic 的 `decorate_messages` 在发送边界（llm_invoker）调用，
  管线/think_loop/内容构建侧只负责 `_layer` 标签，谁都不写 cache_control
- 断点只打在发送副本上（copy-on-write），持久化数据与共享上下文永不被改写
- 跨供应商回退由 llm_manager 用 `strip_cache_control_copy` 适配
  （非 Anthropic 候选收剥离副本）
- 断点预算（每请求 ≤ 4，含 wire tools 数组上的断点）按 `_ANCHOR_LAYERS`
  声明式锚点表放置：各层末消息 + 链尾（无 _layer 的末消息）+ tools 末位补位
- 主回复的亲和键只经请求参数传递，不占用提示词 token；不同会话独立，反思不复用父会话键。
- TTL 由 `prompt_cache_anthropic_ttl`（5m/1h）驱动

litellm 透传事实（anthropic/chat/transformation.py + prompt_templates/factory.py）：
- system 合并消息的 content 块级 cache_control 原样保留
- role=tool 消息的顶层 cache_control 会移入 anthropic tool_result 块
- tools 数组的顶层 cache_control 原样透传
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from core.config import get_config, get_config_bool

# Anthropic 每请求断点硬上限
MAX_BREAKPOINTS = 4

# 头部锚点层（断点打在各层**末消息**上，覆盖整层前缀；按序消耗预算）
# 便签（context 层）不做锚点：它在尾部动态区（后台任务会写，属漂移内容），
# 锚点打漂移内容既浪费断点预算又把易变字节固化进缓存前缀
_ANCHOR_LAYERS = ("stable",)

# 历史锚点层（conversation 末尾，无历史时回退 summary；由配置门控）
_HISTORY_ANCHOR_LAYERS = ("conversation", "summary")

# 消息稳定层只用于窗口估算，无法保证端点实际可读的缓存量。
CACHEABLE_PREFIX_LAYERS = ("stable", "summary")

# scope 上次请求时间（自适应 TTL 用；进程内状态，单调时钟）
_MAX_IDLE_SCOPES = 2048
_scope_last_call: OrderedDict[str, float] = OrderedDict()

# 5m TTL 的视野：闲置超过该值意味着上一轮缓存已过期，本轮必然要重写
_TTL_5M_HORIZON_SECONDS = 300.0


def observe_scope_idle(scope: str) -> float:
    """记录本 scope 的请求时刻，返回距上次请求的闲置秒数（首次返回 0）。

    供自适应 TTL 判定：IM 闲聊间隔经常超过 5m，上一轮 5m 缓存已失效，
    本轮重写时改用 1h TTL 可覆盖后续的慢节奏对话。
    容量达到上限时只淘汰最久未请求的会话，保留其他会话的间隔。
    """
    if not scope:
        return 0.0
    import time
    now = time.monotonic()
    last = _scope_last_call.pop(scope, None)
    _scope_last_call[scope] = now
    if len(_scope_last_call) > _MAX_IDLE_SCOPES:
        _scope_last_call.popitem(last=False)
    return (now - last) if last is not None else 0.0


def release_scope_idle(scope: str) -> None:
    """释放一次性会话的请求时间，避免挤占常驻会话的 TTL 基线。"""
    _scope_last_call.pop(scope, None)


def cache_marker(api_type: str = "", idle_seconds: float = 0.0) -> Dict[str, Any]:
    """构造 cache_control marker（TTL 由配置驱动，默认 5m 短缓存）。

    prompt_cache_anthropic_ttl="1h" 时携带 ttl 字段（写入成本 2x vs 1.25x，
    适合会话间隔 >5min 的场景）。prompt_cache_anthropic_ttl_auto（默认开）
    在 5m 配置下按 scope 闲置时长自适应：闲置超过 5m 说明上轮缓存已过期，
    本次重写改用 1h（仅冷启动这一发付 2x，后续 1h 内的慢节奏对话直接命中）。
    ttl 标记仅真 Anthropic 线（api_type=="anthropic"）注入：兼容网关缺少
    extended-cache-ttl beta 头会 400（与 anthropic_ttl_beta_headers 口径一致）。
    """
    ttl = str(get_config("prompt_cache_anthropic_ttl", "5m")).strip().lower()
    if ttl == "5m" and idle_seconds > _TTL_5M_HORIZON_SECONDS:
        if get_config_bool("prompt_cache_anthropic_ttl_auto", True):
            ttl = "1h"
    if ttl == "1h" and (api_type or "").lower() == "anthropic":
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def session_cache_key(scope: str | None = None) -> str:
    """从本次回复的归属派生固定长度的键。独立直调可沿用显式绑定的用量归属。"""
    if not get_config_bool("prompt_cache_key_enabled", True):
        return ""
    from agent.llm.scope_usage import current_usage_scope, is_ephemeral_scope
    from core.conversation_scope import current_scope

    owner = (current_usage_scope() if scope is None else scope).strip()
    if not owner or owner == "_global" or is_ephemeral_scope(owner) or is_ephemeral_scope(current_scope()):
        return ""
    return "anelf-" + hashlib.sha256(owner.encode("utf-8")).hexdigest()[:32]


def is_tools_breakpoint_enabled() -> bool:
    """wire tools 数组末尾断点开关（整个工具 schema 前缀进缓存）。"""
    return get_config_bool("prompt_cache_tools_breakpoint", True)


def cache_system_prefix(messages: list[dict]) -> list[dict]:
    """在已合并的 Chat Completions 系统消息末尾标记一个缓存断点，保留调用方已有的断点。"""
    if not messages or messages[0].get("role") != "system":
        return messages
    system = messages[0]
    content = system.get("content")
    if not content or count_breakpoints(messages):
        return messages
    parts: list[dict[str, Any]]
    if isinstance(content, str):
        parts = [{"type": "text", "text": content}]
    elif isinstance(content, list) and isinstance(content[-1], dict) and content[-1].get("type") == "text":
        parts = content.copy()
    else:
        return messages
    parts[-1] = {**parts[-1], "cache_control": {"type": "ephemeral"}}
    return [{**system, "content": parts}, *messages[1:]]


def is_anthropic_wire(model: str, api_type: str) -> bool:
    """Anthropic 线判定（决定是否做断点装饰）：按 api_type + 总开关。

    cache_control 断点是 Anthropic 协议字段，是否装饰只取决于 api_type，
    不看模型名——走 openai 协议的端点即便模型名叫 claude 也不该加 anthropic
    断点（字段会被拒或忽略）。model 参数保留仅为兼容既有调用签名。
    """
    if not get_config_bool("prompt_cache_anthropic_breakpoint", True):
        return False
    return (api_type or "").lower() == "anthropic"


def count_breakpoints(messages: List[Dict]) -> int:
    """统计消息列表上已声明的断点数（顶层 + content 块级）。"""
    count = 0
    for msg in messages:
        if msg.get("cache_control") is not None:
            count += 1
        content = msg.get("content")
        if isinstance(content, list):
            count += sum(
                1 for part in content
                if isinstance(part, dict) and part.get("cache_control") is not None
            )
    return count


def first_cache_marker(messages: List[Dict]) -> Optional[Dict[str, Any]]:
    """取消息列表上第一个 cache_control marker 的副本（供 tools 断点复用 TTL）。"""
    for msg in messages:
        marker = msg.get("cache_control")
        if marker is not None:
            return dict(marker)
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("cache_control") is not None:
                    return dict(part["cache_control"])
    return None


def apply_tools_breakpoint(
    tools: Optional[List[Dict]], *, api_type: str = "", marker: Optional[Dict[str, Any]] = None,
) -> Optional[List[Dict]]:
    """在 wire tools 数组末尾 schema 注入断点（不改写入参，返回新列表）。

    整个工具数组随末 schema 进入缓存：配合工具排序确定性 + sticky 激活，
    数组跨会话字节稳定；人设/目录文本变更时工具数组前缀仍可命中。
    marker 缺省时按 api_type 新建；调用方传入消息侧已有 marker 时复用，
    保证同一请求内 tools 与 messages 断点的 TTL 一致。
    """
    if not tools:
        return tools
    return [*tools[:-1], {**tools[-1], "cache_control": marker or cache_marker(api_type)}]


def _select_anchor_targets(messages: List[Dict], *, tail_anchor: bool = True) -> List[Dict]:
    """按声明式锚点表选出断点目标消息（≤ MAX_BREAKPOINTS 个）。

    布局：stable/context 层末消息（覆盖整层前缀）→ 历史末消息
    （conversation 末尾，无历史回退 summary；配置可关）→ 链尾
    （无 _layer 标签的末消息 = think_loop 逐轮追加的工具链；
    随链增长前移，下轮命中本轮增量缓存）。

    tail_anchor=False 用于一次性调用（前缀+尾部指令不会再被原样重发，
    如压缩摘要）：层锚点保留以命中既有缓存读，链尾增量锚点省略——
    它写入的缓存条目没有任何后续请求会读，是纯写入费。
    """
    targets: List[Dict] = []

    def _last_of(pred: Any) -> Optional[Dict]:
        found: Optional[Dict] = None
        for msg in messages:
            if pred(msg):
                found = msg
        return found

    for layer in _ANCHOR_LAYERS:
        target = _last_of(lambda m, lay=layer: m.get("_layer") == lay)
        if target is not None:
            targets.append(target)
    # 历史锚点（配置门控）
    if get_config_bool("prompt_cache_summary_breakpoint", True):
        target = None
        for layer in _HISTORY_ANCHOR_LAYERS:
            target = _last_of(lambda m, lay=layer: m.get("_layer") == lay)
            if target is not None:
                break
        if target is not None:
            targets.append(target)
    # 链尾锚点：无 _layer 的末消息（管线构建的消息全部带标签，
    # 无标签即 think_loop 追加的工具链/并入的新消息）
    if tail_anchor:
        chain_tail = _last_of(lambda m: m.get("_layer") is None)
        if chain_tail is not None:
            targets.append(chain_tail)
    return targets[:MAX_BREAKPOINTS]


def decorate_messages(
    messages: List[Dict], *, anthropic: bool, api_type: str = "", idle_seconds: float = 0.0,
    tail_anchor: bool = True,
) -> List[Dict]:
    """消息缓存断点装饰的唯一入口（发送边界调用，copy-on-write，零拷贝优先）。

    - 非 Anthropic 线：消息带断点时返回剥离副本（防御），否则原样返回
    - Anthropic 线：先剥离既有断点（幂等），再按锚点表重放置 ≤4 个
    - idle_seconds：本 scope 距上次请求的闲置秒数，驱动自适应 TTL（cache_marker）
    - tail_anchor：是否打链尾增量锚点；一次性调用（压缩摘要等）传 False
      避免写入永不命中的缓存条目

    tools 数组断点不归此管（llm_client 传输层按预算门控补位）。
    入参消息与调用方上下文共享 dict，本函数绝不原地改写。
    """
    if not anthropic:
        if count_breakpoints(messages) == 0:
            return messages
        return strip_cache_control_copy(messages)

    targets = _select_anchor_targets(messages, tail_anchor=tail_anchor)
    target_ids = {id(m) for m in targets}
    decorated: List[Dict] = []
    for msg in messages:
        has_top = msg.get("cache_control") is not None
        content = msg.get("content")
        has_block = isinstance(content, list) and any(
            isinstance(p, dict) and p.get("cache_control") is not None for p in content
        )
        is_target = id(msg) in target_ids
        if not has_top and not has_block and not is_target:
            decorated.append(msg)  # 零拷贝共享
            continue
        copied = {k: v for k, v in msg.items() if k != "cache_control"}
        if has_block and isinstance(content, list):
            copied["content"] = [
                {k: v for k, v in p.items() if k != "cache_control"}
                if isinstance(p, dict) else p
                for p in content
            ]
        if is_target:
            copied["cache_control"] = cache_marker(api_type, idle_seconds)
        decorated.append(copied)
    return decorated


def strip_cache_control_copy(messages: List[Dict]) -> List[Dict]:
    """非破坏式剥离：返回无 cache_control 的新列表（仅拷贝含断点的消息）。

    跨供应商回退场景：断点是 Anthropic 专属字段，泄露到 OpenAI 兼容端点
    可能被严格校验拒绝；原列表与 think_loop 上下文共享 dict，禁止原地剥离。
    """
    result: List[Dict] = []
    for msg in messages:
        has_top = msg.get("cache_control") is not None
        content = msg.get("content")
        has_block = isinstance(content, list) and any(
            isinstance(p, dict) and p.get("cache_control") is not None for p in content
        )
        if not has_top and not has_block:
            result.append(msg)  # 无断点消息零拷贝共享
            continue
        copied = {k: v for k, v in msg.items() if k != "cache_control"}
        if has_block and isinstance(content, list):
            copied["content"] = [
                {k: v for k, v in p.items() if k != "cache_control"}
                if isinstance(p, dict) else p
                for p in content
            ]
        result.append(copied)
    return result


def anthropic_ttl_beta_headers(api_type: str) -> Dict[str, str]:
    """1h TTL 所需的 Anthropic beta 头（5m 或非 Anthropic 线返回空）。

    ttl="1h"（显式配置）或 ttl_auto 开启（自适应可能把单次请求切到 1h）时
    都携带 extended-cache-ttl beta 头——beta 头是特性开关，5m 请求携带无害；
    官方端点缺此头而 marker 带 ttl=1h 会 400。
    """
    if api_type != "anthropic":
        return {}
    if str(get_config("prompt_cache_anthropic_ttl", "5m")).strip().lower() == "1h":
        return {"anthropic-beta": "extended-cache-ttl-2025-04-11"}
    if get_config_bool("prompt_cache_anthropic_ttl_auto", True):
        return {"anthropic-beta": "extended-cache-ttl-2025-04-11"}
    return {}
