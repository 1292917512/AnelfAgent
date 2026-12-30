"""前缀稳定性运行时守卫 — 分层哈希链校验与缓存断裂归因。

设计动机（运行时不变式思想，适配为
轻量观测版）：AnelfAgent 的前缀字节稳定性由声明式变动率分层 + 纪律维护，
缺少一个在发送边界独立校验"前缀是否真的没变"的机制。本模块补上这一环——
在每次 LLM 调用前对前缀层消息逐条计算哈希，与同 scope 上一次调用的哈希链
比对，首个不一致的位置即缓存断裂点。

与 ContextSnapshot._categorize 的区别：那是层聚合 sha1（整层一个哈希，
只能定位到层），本模块是逐消息前缀链（能定位到层内第几条消息变了）。

架构纪律：
- **仅观测不阻断**（fail-open）：check 只返回归因 dict，绝不修改 messages、
  不抛异常、不拦截请求。任何内部异常静默吞掉返回 None。
- 哈希复用 PromptCacheManager.compute_hash（sha256[:16]），与分层缓存同口径。
- 守卫的层由 prefix_guard_layers 配置驱动，默认稳定前缀三层
  （stable/summary/conversation）；conversation 随对话纯追加，比对逻辑
  对"追加"免疫（只报既有位置的改动），故纳入守卫可覆盖历史层漂移。
"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from agent.context.message_schema import INTERNAL_MESSAGE_KEYS
from agent.llm.request_prefix import RequestPrefix
from core.config import get_config
from core.log import log

# 默认守卫层：字节稳定前缀（stable/summary）+ 纯追加历史（conversation）。
# 与 prompt_cache.CACHEABLE_PREFIX_LAYERS 的关系：后者是"理论可命中前缀"
# （快照 expected_prefix_tokens 口径），本守卫层是其超集（多 conversation，
# 用于捕捉历史层被意外改写）。
_DEFAULT_GUARDED_LAYERS = ("stable", "summary", "conversation")
_BASE_MESSAGE_KEYS = frozenset(("role", "content", *INTERNAL_MESSAGE_KEYS))

# 合法断裂标记的携带窗口：覆盖折后/压后首轮调用及其失败重试链
# （退避重试与首轮共享同一冷前缀，低命中同属合法重写代价）
_LEGAL_BREAK_TTL_SECONDS = 120.0


def _guarded_layers() -> Tuple[str, ...]:
    """守卫层清单（逗号分隔配置，缺省默认三层）。"""
    raw = get_config("prefix_guard_layers", "") or ""
    layers = tuple(x.strip() for x in raw.split(",") if x.strip())
    return layers or _DEFAULT_GUARDED_LAYERS


def message_fingerprint(msg: dict) -> str:
    """消息层对照基准，覆盖角色、内容和供应商扩展，排除发送前剥离的内部标记。"""
    from agent.context.prompt_layers import PromptCacheManager

    content = msg.get("content")
    extra = {k: v for k, v in msg.items() if k not in _BASE_MESSAGE_KEYS}
    try:
        data = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
        fields = json.dumps(extra, ensure_ascii=False, sort_keys=True, default=str) if extra else ""
    except (TypeError, ValueError):
        data, fields = str(content), str(extra)
    return PromptCacheManager.compute_hash(str(msg.get("role", "")), type(content).__name__, data, fields)


@dataclass(slots=True)
class Prewarm:
    """一次投机调用的进度，仅用于同会话的下一次真实首轮对照。"""

    model: str
    ready_at: float = 0.0
    superseded: bool = False


class PrefixGuard:
    """前缀稳定性守卫（单例）：维护 per-scope 哈希链并检测断裂。

    线程安全说明：本项目单事件循环运行，check/update 均在事件循环内调用，
    无需加锁；哈希链按 scope 隔离，跨频道互不干扰。
    """

    _MAX_SCOPES = 1024
    _MAX_REQUEST_PREFIXES = 128

    def __init__(self) -> None:
        # (scope, kind) → 上一次调用的前缀层哈希链 [(layer, msg_hash), ...]
        # 按调用用途分键：reply/reflect/compress 各自前缀族独立，
        # 避免主对话与辅助调用交替时跨族误报断裂
        self._chains: OrderedDict[Tuple[str, str], List[Tuple[str, str]]] = OrderedDict()
        self._requests: OrderedDict[tuple[str, str], RequestPrefix] = OrderedDict()
        self._prewarms: dict[str, Prewarm] = {}
        # scope → (合法断裂原因, 窗口截止时刻)：折叠与压缩是已知的前缀重写，
        # 登记后下次校验重建基线（不误报断裂），并把原因带给快照记录——
        # 缓存命中率列表借此与"平台波动"（前缀稳定但命中低）准确区分
        self._legal_breaks: Dict[str, Tuple[str, float]] = {}
        # 累计断裂次数（供可观测性）
        self.drift_count: int = 0
        self.check_count: int = 0

    @staticmethod
    def _build_chain(messages: List[Dict], layers: Tuple[str, ...]) -> List[Tuple[str, str]]:
        """按消息顺序提取守卫层消息的 (layer, hash) 链。"""
        layer_set = set(layers)
        chain: List[Tuple[str, str]] = []
        for msg in messages:
            layer = msg.get("_layer")
            if layer not in layer_set:
                continue
            chain.append((layer, message_fingerprint(msg)))
        return chain

    def check(self, scope: str, messages: List[Dict], kind: str = "reply") -> Optional[Dict[str, Any]]:
        """校验前缀稳定性并更新基线，返回首个断裂归因（稳定则 None）。

        kind 为调用用途（reply/reflect/compress…），与 scope 共同构成基线键，
        隔离不同前缀族。fail-open：任何异常静默返回 None，绝不影响调用流程。
        """
        try:
            return self._check_impl(scope, messages, kind)
        except Exception as exc:
            log(f"PrefixGuard 校验异常已忽略: {exc}", "DEBUG", tag="缓存")
            return None

    def _check_impl(self, scope: str, messages: List[Dict], kind: str) -> Optional[Dict[str, Any]]:
        self.check_count += 1
        layers = _guarded_layers()
        current = self._build_chain(messages, layers)
        key = (scope, kind)
        previous = self._chains.get(key)
        self._chains[key] = current
        self._chains.move_to_end(key)
        while len(self._chains) > self._MAX_SCOPES:
            self._chains.popitem(last=False)

        if previous is None:
            return None  # 无基线（该 scope 首次调用）

        # 逐位比对既有前缀：current 应为 previous 的追加扩展
        shared = min(len(previous), len(current))
        for i in range(shared):
            if previous[i] != current[i]:
                self.drift_count += 1
                drift = {
                    "broken_at_index": i,
                    "layer": current[i][0],
                    "prev_hash": previous[i][1],
                    "cur_hash": current[i][1],
                    "prev_len": len(previous),
                    "cur_len": len(current),
                }
                log(
                    f"前缀断裂 [{scope}/{kind}] 层={current[i][0]} 位置={i} "
                    f"({previous[i][1]} -> {current[i][1]})",
                    "DEBUG", tag="缓存",
                )
                return drift

        if len(current) < len(previous):
            # 守卫链收缩 = 既有前缀消息被删除/压缩，同样是断裂
            self.drift_count += 1
            return {
                "broken_at_index": len(current),
                "layer": previous[len(current)][0],
                "prev_hash": previous[len(current)][1],
                "cur_hash": None,
                "reason": "guarded_chain_shrunk",
                "prev_len": len(previous),
                "cur_len": len(current),
            }

        return None  # current 是 previous 的纯追加，前缀稳定

    def request_prefix(self, scope: str, kind: str) -> RequestPrefix:
        """只比较同一会话及用途的真实请求，限制目录签名在内存中的保留数。"""
        key = (scope, kind)
        baseline = self._requests.get(key)
        if baseline is None:
            baseline = self._requests[key] = RequestPrefix()
            if len(self._requests) > self._MAX_REQUEST_PREFIXES:
                self._requests.popitem(last=False)
        else:
            self._requests.move_to_end(key)
        return baseline

    def begin_prewarm(self, scope: str, model: str) -> Prewarm:
        """折叠、压缩或真实首轮已接手时，之前的预热不能覆盖新观察。"""
        self.take_prewarm(scope)
        if len(self._prewarms) >= self._MAX_SCOPES:
            self.take_prewarm(next(iter(self._prewarms)))
        record = self._prewarms[scope] = Prewarm(model)
        return record

    def take_prewarm(self, scope: str) -> Prewarm | None:
        record = self._prewarms.pop(scope, None)
        if record is not None:
            record.superseded = True
            if record.ready_at:
                return record
        return None

    def reset(self, scope: Optional[str] = None) -> None:
        """清空基线（scope=None 清全部，否则清该 scope 下所有用途的基线）。
        压缩/折叠/人设切换后可主动重置，避免把已知的整体重写误报为断裂。"""
        if scope is None:
            self._chains.clear()
            self._requests.clear()
            self._legal_breaks.clear()
            for record in self._prewarms.values():
                record.superseded = True
            self._prewarms.clear()
        else:
            self.take_prewarm(scope)
            for key in [k for k in self._requests if k[0] == scope]:
                self._requests.pop(key)
            for key in [k for k in self._chains if k[0] == scope]:
                self._chains.pop(key, None)
            self._legal_breaks.pop(scope, None)

    def note_legal_break(self, scope: str, reason: str) -> None:
        """登记合法断裂（fold=对话折叠 / compress=上下文压缩）。

        折叠与压缩是已知的前缀整体重写：清空该 scope 全部基线（下次校验
        重建，不误报断裂），并以短窗口标记携带原因——llm_invoker 在窗口内
        的调用经 legal_break_reason 取因写入快照记录，使缓存命中率列表
        能把"合法重写后首轮低命中"与供应商侧波动/真实漂移准确区分。
        """
        if not scope:
            return
        self.reset(scope)
        self._legal_breaks[scope] = (
            reason, time.monotonic() + _LEGAL_BREAK_TTL_SECONDS)
        while len(self._legal_breaks) > self._MAX_SCOPES:
            self._legal_breaks.pop(next(iter(self._legal_breaks)))

    def legal_break_reason(self, scope: str) -> Optional[str]:
        """该 scope 当前是否处于合法断裂窗口内（窥视不消耗；过期惰性清除）。

        窗口非一次性：折后首轮失败的重试链与首轮共享同一冷前缀，低命中
        同属折后代价，窗口内每次调用都应能取到原因。
        """
        if not scope:
            return None
        entry = self._legal_breaks.get(scope)
        if entry is None:
            return None
        reason, expires_at = entry
        if time.monotonic() > expires_at:
            self._legal_breaks.pop(scope, None)
            return None
        return reason

    def stats(self) -> Dict[str, Any]:
        return {
            "check_count": self.check_count,
            "drift_count": self.drift_count,
            "tracked_scopes": len(self._chains),
        }


def note_scope_legal_break(scope_type: str, scope_id: str, reason: str) -> None:
    """按存储层 (scope_type, scope_id) 登记合法断裂（fold/compress/refold 共用）。

    换算为与 LLM 调用一致的 entity_scope 后登记；观测性登记 fail-open，
    任何异常静默吞掉，不影响调用方主流程。
    """
    try:
        from agent.messages import build_entity_scope
        prefix_guard.note_legal_break(build_entity_scope(scope_type, "", scope_id), reason)
    except Exception as exc:
        log(f"登记前缀变化失败: {exc}", "DEBUG", tag="缓存")


# 全局单例
prefix_guard = PrefixGuard()
