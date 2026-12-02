"""通道测速的原生归因、预算与速度警告。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.judgment import diagnostics as judgment
from agent.judgment.engine import JudgmentConfig
from agent.judgment.types import JudgmentError
from core.tool_errors import ErrorCause


@pytest.mark.parametrize("elapsed,slow", [(0.2, False), (1.2, False), (2.999, False), (3.0, True), (3.2, True)])
@pytest.mark.parametrize("budget", [2.0, 5.0])
@pytest.mark.parametrize("key", ["", "configured"])
async def test_speed_and_native_source_are_reported(monkeypatch, elapsed, slow, budget, key, complete_judgment_probe):
    cfg = JudgmentConfig(True, key, "http://localhost:8090", "jev", 30, True, "", "low")
    monkeypatch.setattr(judgment, "load_config", lambda: cfg)
    monkeypatch.setattr(judgment, "get_config_float", lambda name, default: budget if name == "judgment_gate_timeout" else default)
    native = AsyncMock(return_value=complete_judgment_probe)
    monkeypatch.setattr(judgment, "get_judgment_engine", lambda: SimpleNamespace(judge=native))
    times = iter([0, elapsed])
    monkeypatch.setattr(judgment, "time", SimpleNamespace(monotonic=lambda: next(times)))
    result = await judgment.test_inference()
    assert result["ok"] and result["slow"] is slow
    assert result["latency_ms"] == elapsed * 1000
    assert result["gate_budget_ms"] == budget * 1000 and result["slow_after_ms"] == 3000
    assert native.await_args.kwargs["native_only"] is True


async def test_native_failure_is_not_disguised_by_fallback(monkeypatch):
    cfg = JudgmentConfig(True, "", "http://localhost:8090", "StartLux-Decision-27B", 30, True, "", "low")
    monkeypatch.setattr(judgment, "load_config", lambda: cfg)
    native = AsyncMock(side_effect=JudgmentError("unavailable", cause=ErrorCause.NETWORK, retryable=True))
    monkeypatch.setattr(judgment, "get_judgment_engine", lambda: SimpleNamespace(judge=native))
    result = await judgment.test_inference()
    assert not result["ok"] and result["cause"] == "network"
    assert "latency_ms" in result
    assert result["source"] == "typesafe" and native.await_args.kwargs["native_only"]


async def test_partial_probe_or_incorrect_visual_result_cannot_pass(monkeypatch, complete_judgment_probe):
    from agent.judgment.types import ChoiceAnswer, JudgmentReport, JudgmentSource

    cfg = JudgmentConfig(True, "", "http://localhost:8090", "jev", 30, False, "", "low")
    monkeypatch.setattr(judgment, "load_config", lambda: cfg)
    partial = complete_judgment_probe.model_copy(deep=True)
    partial.answers.pop("severity")
    partial.missing.append("severity")
    wrong = JudgmentReport(source=JudgmentSource.TYPESAFE, answers={
        "first": ChoiceAnswer(choice="blue", confidence=1, probabilities={"blue": 1, "red": 0, "green": 0})})
    wrong_team = complete_judgment_probe.model_copy(deep=True)
    wrong_team.answers["team"] = ChoiceAnswer(choice="billing", confidence=1, probabilities={"billing": 1, "support": 0, "engineering": 0})
    native = AsyncMock(side_effect=[partial, wrong_team, wrong])
    monkeypatch.setattr(judgment, "get_judgment_engine", lambda: SimpleNamespace(judge=native))
    assert not (await judgment.test_inference())["ok"]
    assert not (await judgment.test_inference())["ok"]
    assert not (await judgment.test_inference(case="single"))["ok"]
    assert native.await_args.kwargs["native_only"] and len(native.await_args.kwargs["images"]) == 1


async def test_test_request_has_a_total_deadline_and_propagates_cancellation(monkeypatch):
    cfg = JudgmentConfig(True, "configured", "https://test", "jev", 0.01, True, "", "low")
    monkeypatch.setattr(judgment, "load_config", lambda: cfg)
    cancelled = []

    async def pending(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(judgment, "get_judgment_engine", lambda: SimpleNamespace(judge=pending))
    assert (await judgment.test_inference())["cause"] == "timeout"
    assert cancelled == [True]
    task = asyncio.create_task(judgment.test_inference())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
