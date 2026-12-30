"""未接收首条消息前也可读取已装配的运行时阶段。"""

from types import SimpleNamespace
from unittest.mock import patch

from agent.mind.autonomous import MindPhase
from agent.mind.pending_inputs import PendingInput
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.runtime.agent_app import AgentApp


def test_status_uses_registered_runtime_before_lazy_binding() -> None:
    app = AgentApp()
    runtime = SimpleNamespace(mind=SimpleNamespace(phase=MindPhase.IDLE), pfc=PrefrontalCortex(SimpleNamespace()))
    with patch("agent.runtime.singleton.get_runtime", return_value=runtime):
        assert app.get_status_info()["mind_phase"] == "idle"


def test_uninitialized_runtime_is_unknown() -> None:
    with patch("agent.runtime.singleton.get_runtime", return_value=None):
        assert AgentApp().get_status_info()["mind_phase"] == "unknown"


def test_pending_status_distinguishes_scopes_from_direct_wait_and_updates_on_partial_ack() -> None:
    app = AgentApp()
    pfc = PrefrontalCortex(SimpleNamespace())
    runtime = SimpleNamespace(mind=SimpleNamespace(phase=MindPhase.IDLE), pfc=pfc)
    scope = "group_qq:42"
    second = 1_000_000_000
    pfc.pending_group.append(scope)
    pfc.set_adapter_key(scope, "qq")
    signal = pfc.get_pending_signal(scope)
    assert signal
    signal.record(PendingInput(second, "ambient", "qq", row_id=1))
    signal.record(PendingInput(second, "first", "qq", row_id=2, addressed=True, queued_ns=12 * second))
    signal.record(PendingInput(30 * second, "second", "qq", row_id=3, addressed=True, received_ns=31 * second))
    with patch("agent.runtime.singleton.get_runtime", return_value=runtime), patch("time.time_ns", return_value=60 * second):
        status = app.get_status_info()
        assert status["queue_size"] == 0 and status["pending_sessions"] == 1
        assert status["oldest_direct_wait_seconds"] == 48 and "first" not in str(status)
        assert status["oldest_unseen_seconds"] == 48
        messages = [{"_source": {"origin": "cross_channel_narrative", "scope": scope, "id": 2, "ts_ns": second}}]
        with pfc.presenting_notifications(messages):
            assert app.get_status_info()["oldest_unseen_seconds"] == 29
            assert pfc.pending_conversations()[0]["unseen_seconds"] == 29
        pfc.observe_notifications(messages)
        assert app.get_status_info()["oldest_unseen_seconds"] == 29
        assert app.get_status_info()["oldest_direct_wait_seconds"] == 48
        pfc.consume_scope_task(scope, row_ids=frozenset({2}))
        assert app.get_status_info()["oldest_direct_wait_seconds"] == 29
        signal = pfc.get_pending_signal(scope)
        assert signal
        signal.observe_notice(3, 30 * second, 59 * second, full=True)
        assert app.get_status_info()["oldest_unseen_seconds"] == 0
        assert app.get_status_info()["oldest_direct_wait_seconds"] == 29
        pfc.consume_scope_task(scope, row_ids=frozenset({3}))
        assert app.get_status_info()["oldest_direct_wait_seconds"] == 0
        assert app.get_status_info()["pending_sessions"] == 1
        pfc.consume_scope_task(scope)
        assert app.get_status_info()["pending_sessions"] == 0
