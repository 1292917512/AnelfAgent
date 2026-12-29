"""QQ 主动消息状态。只记录平台返回的事实，发送时不据此选取回复目标或拦截请求。

模型可见：当前目标近期关闭主动消息时，在动态上下文说明被动回复条件及可核对的接口。
Token 影响：仅命中时增加约 80 个 token，不轮询平台。
缓存影响：按账号和完整会话在内存短期保存，不改稳定前缀或会话历史。
"""

from collections import OrderedDict
from collections.abc import Callable
from time import monotonic
from typing import NamedTuple

from core.context_provider import ContextProviderRegistry, ProviderMeta, ProviderSnapshot

from .events import Target

GROUP_PROACTIVE_DENIED = "40034105"
_EVENTS = {"GROUP_MSG_REJECT": False, "GROUP_MSG_RECEIVE": True,
           "C2C_MSG_REJECT": False, "C2C_MSG_RECEIVE": True}
_TTL = 600


def reply_hint(target: Target) -> str:
    check = "可用 qqbot_get_group_bot_state 核对群状态。" if target.kind == "group" else ""
    return (f"{check}若确实在回复，可用 reply_to_message_id 指向本会话窗口内的入站原消息。"
            "引用已发消息不提供被动回复资格。")


class _Observation(NamedTuple):
    started: float
    allowed: bool
    target: Target


class ProactiveMessages:
    """一个 AppID 的有界观察记录。晚返回的旧查询不能覆盖更新的事件或投递结果。"""

    provider_name = "qqbot_proactive"

    def __init__(self, enabled: Callable[[], bool]) -> None:
        self._enabled = enabled
        self._states: OrderedDict[str, _Observation] = OrderedDict()

    def register(self) -> None:
        ContextProviderRegistry.register(ProviderMeta(
            name=self.provider_name, priority=30, max_tokens=120, instance=self,
            inject_key="qqbot_context_inject", description="QQ 当前会话近期的主动消息限制",
        ))

    def unregister(self) -> None:
        if any(m.name == self.provider_name and m.instance is self for m in ContextProviderRegistry.get_all()):
            ContextProviderRegistry.unregister(self.provider_name)

    def observe(self, target: Target, allowed: object, started: float) -> None:
        if not isinstance(allowed, bool) or target.kind not in {"group", "c2c"}:
            return
        scope = target.scope
        current = self._states.get(scope)
        if current and current.started > started:
            return
        self._states[scope] = _Observation(started, allowed, target)
        self._states.move_to_end(scope)
        if len(self._states) > 2048:
            self._states.popitem(last=False)

    def event(self, name: str, address: str, started: float) -> None:
        if name in _EVENTS:
            self.observe(Target.parse(address), _EVENTS[name], started)

    async def provide(self, scope: str) -> ProviderSnapshot | None:
        state = self._states.get(scope)
        if not state or state.allowed or monotonic() - state.started >= _TTL or not self._enabled():
            return None
        return ProviderSnapshot(content="QQ 近期提示当前会话关闭了主动消息。" + reply_hint(state.target))
