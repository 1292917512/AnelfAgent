"""judgment 引擎测试：通道选择与降级语义。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.judgment import client as client_mod
from agent.judgment import engine as engine_mod
from agent.judgment.client import SystemOneClient
from agent.judgment.engine import JudgmentConfig, JudgmentEngine
from agent.judgment.health import judgment_health
from agent.judgment.probes import probe_sample
from agent.judgment.protocol import JudgmentRequest
from agent.judgment.types import (
    JudgmentError,
    JudgmentReport,
    JudgmentSource,
    NoulAnswer,
    parse_questions,
)
from core.tool_errors import ErrorCause


@pytest.mark.parametrize("body", [[], "bad gateway", {"error": "busy"}])
def test_non_object_http_error_keeps_structured_failure(body):
    error = SystemOneClient._http_error(httpx.Response(503, json=body))
    assert error.cause == ErrorCause.NETWORK and error.retryable


def test_explicit_answer_type_must_match_question():
    with pytest.raises(JudgmentError):
        SystemOneClient._parse_response({"answers": {"q": {"type": "score", "noul": 0.9}}}, _questions())


@pytest.mark.parametrize("usage", [[1], {"input_tokens": "broken"}])
def test_invalid_usage_is_a_judgment_error(usage):
    with pytest.raises(JudgmentError):
        SystemOneClient._parse_response({"answers": {"q": {"type": "noul", "noul": 0.5}}, "usage": usage}, _questions())


def _cfg(**overrides: Any) -> JudgmentConfig:
    base: Dict[str, Any] = dict(
        enabled=True,
        api_key="",
        base_url="https://api.typesafe.ai" if overrides.get("api_key") else "",
        model="jev-latest",
        timeout=30.0,
        fallback_enabled=True,
        fallback_model="",
        fallback_effort="low",
    )
    base.update(overrides)
    return JudgmentConfig(**base)


def _questions() -> Dict[str, Any]:
    return parse_questions([{"id": "q", "type": "noul", "instructions": "成立吗？"}])


def _report(source: JudgmentSource) -> JudgmentReport:
    return JudgmentReport(answers={"q": NoulAnswer(noul=0.9)}, source=source, model="m")


@pytest.fixture
def engine() -> JudgmentEngine:
    return JudgmentEngine()


class TestChannelResolution:
    def test_disabled(self) -> None:
        assert _cfg(enabled=False).channel == "disabled"

    def test_native_when_key(self) -> None:
        assert _cfg(api_key="k").channel == "typesafe"

    def test_fallback_without_key(self) -> None:
        assert _cfg().channel == "llm_fallback"

    def test_unavailable_without_anything(self) -> None:
        assert _cfg(fallback_enabled=False).channel == "unavailable"

    def test_address_alone_enables_local_service(self) -> None:
        cfg = _cfg(base_url="http://127.0.0.1:8090")
        assert cfg.native_configured and cfg.channel == "typesafe"
        assert cfg.base_url == "http://127.0.0.1:8090"



class TestJudge:
    async def test_disabled_rejected(self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg(enabled=False))
        with pytest.raises(JudgmentError) as exc_info:
            await engine.judge("state", _questions())
        assert exc_info.value.cause == ErrorCause.STATE

    async def test_empty_questions_rejected(self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg())
        with pytest.raises(JudgmentError) as exc_info:
            await engine.judge("state", {})
        assert exc_info.value.cause == ErrorCause.PARAM

    async def test_no_key_goes_fallback(self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg())
        called: Dict[str, Any] = {}

        async def fake_native(*args: Any, **kwargs: Any) -> JudgmentReport:
            raise AssertionError("无密钥不应走原生通道")

        async def fake_fallback(self: Any, cfg: Any, state: Any, questions: Any, *, purpose: str) -> JudgmentReport:
            assert purpose == "judgment"
            called["hit"] = True
            return _report(JudgmentSource.LLM_FALLBACK)

        monkeypatch.setattr(JudgmentEngine, "_judge_native", fake_native)
        monkeypatch.setattr(JudgmentEngine, "_judge_fallback", fake_fallback)
        report = await engine.judge("state", _questions())
        assert report.source == JudgmentSource.LLM_FALLBACK and called["hit"]

    async def test_native_success(self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg(api_key="k"))

        async def fake_native(self: Any, cfg: Any, request: Any) -> JudgmentReport:
            return _report(JudgmentSource.TYPESAFE)

        monkeypatch.setattr(JudgmentEngine, "_judge_native", fake_native)
        report = await engine.judge("state", _questions())
        assert report.source == JudgmentSource.TYPESAFE

    @pytest.mark.parametrize("native_only,model_id", [(False, ""), (True, ""), (False, "pinned")])
    async def test_review_respects_routing_and_remaining_budget(
        self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch, native_only: bool, model_id: str,
    ) -> None:
        cfg = _cfg(api_key="k", fallback_models=("second",))
        monkeypatch.setattr(engine_mod, "load_config", lambda mid="": cfg)
        native = AsyncMock(return_value=_report(JudgmentSource.TYPESAFE))
        clock = SimpleNamespace(monotonic=lambda: 2.0 if native.await_count else 0.0)
        monkeypatch.setattr(engine_mod, "time", clock)
        fallback = AsyncMock(return_value=_report(JudgmentSource.LLM_FALLBACK))
        monkeypatch.setattr(engine, "_judge_native", native)
        monkeypatch.setattr(engine, "_judge_fallback", fallback)
        report = await engine.judge(
            "state", _questions(), native_only=native_only, model_id=model_id, timeout=5, accept_native=lambda _: False,
        )
        native.assert_awaited_once()
        if native_only or model_id:
            fallback.assert_not_awaited()
            assert report.source == JudgmentSource.TYPESAFE
        else:
            fallback.assert_awaited_once()
            assert fallback.await_args.args[0].timeout == 3
            assert report.source == JudgmentSource.LLM_FALLBACK

    async def test_native_failure_degrades(self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg(api_key="k"))

        async def fake_native(self: Any, cfg: Any, request: Any) -> JudgmentReport:
            raise JudgmentError("网络抖动", cause=ErrorCause.NETWORK, retryable=True)

        async def fake_fallback(self: Any, cfg: Any, state: Any, questions: Any, *, purpose: str) -> JudgmentReport:
            return _report(JudgmentSource.LLM_FALLBACK)

        monkeypatch.setattr(JudgmentEngine, "_judge_native", fake_native)
        monkeypatch.setattr(JudgmentEngine, "_judge_fallback", fake_fallback)
        report = await engine.judge("state", _questions())
        assert report.source == JudgmentSource.LLM_FALLBACK

    async def test_native_failure_no_fallback_reraise(
        self, engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            engine_mod, "load_config", lambda: _cfg(api_key="k", fallback_enabled=False)
        )

        async def fake_native(self: Any, cfg: Any, request: Any) -> JudgmentReport:
            raise JudgmentError("凭据无效", cause=ErrorCause.CONFIG, retryable=False)

        monkeypatch.setattr(JudgmentEngine, "_judge_native", fake_native)
        with pytest.raises(JudgmentError) as exc_info:
            await engine.judge("state", _questions())
        assert exc_info.value.cause == ErrorCause.CONFIG


@pytest.mark.parametrize("address,path", [
    ("http://127.0.0.1:8090", "/v1/systemone"),
    ("http://localhost:8090/v1/", "/v1/systemone"),
    ("http://[::1]:8090/v1/systemone/", "/v1/systemone"),
    ("https://example.test/decision/v1", "/decision/v1/systemone"),
    ("https://example.test/decision/", "/decision/v1/systemone"),
])
@pytest.mark.parametrize("key", ["", "provider-key"])
async def test_cloud_and_local_use_same_protocol(monkeypatch, address, path, key):
    """真实引擎和 HTTPX 编码通过同一客户端发送三题型，不生成伪造认证头。"""
    import json

    cfg = _cfg(base_url=address, api_key=key, model="StartLux-Decision-27B")
    monkeypatch.setattr(engine_mod, "load_config", lambda: cfg)
    questions = parse_questions([
        {"id": "q", "type": "noul", "instructions": "成立吗？"},
        {"id": "team", "type": "choice", "instructions": "分类", "criteria": {"a": "A", "b": "B"}},
        {"id": "severity", "type": "score", "instructions": "等级", "criteria": ["低", "高"]},
    ])
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST" and request.url.path == path
        assert request.headers.get("Authorization") == (f"Bearer {key}" if key else None)
        payload = json.loads(request.content)
        assert payload["model"] == cfg.model and payload["state"] == {"text": "事实"}
        assert set(payload["questions"]) == {"q", "team", "severity"}
        return httpx.Response(200, json={"answers": {
            "q": {"type": "noul", "noul": 0.95},
            "team": {"type": "choice", "choice": "a", "confidence": 0.8, "probabilities": {"a": 0.9, "b": 0.1}},
            "severity": {"type": "score", "score": 0.8, "confidence": 0.6,
                         "legend": {"0": "低", "1": "高"}, "probabilities": {"0": 0.2, "1": 0.8}},
        }, "model": cfg.model, "usage": {"input_tokens": 120, "output_tokens": 0}})

    monkeypatch.setattr(client_mod, "async_network_client",
                        lambda proxy_mode, **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs))
    report = await JudgmentEngine().judge({"text": "事实"}, questions, native_only=True)
    assert report.source == JudgmentSource.TYPESAFE and report.model == cfg.model
    assert len(report.answers) == 3 and report.usage.output_tokens == 0 and len(requests) == 1


@pytest.mark.parametrize("address", ["localhost:8090", "file:///model.gguf", "https://u:p@host", "http://host?q=key", "http://host#hash", "http://host:invalid"])
def test_invalid_service_address_is_a_configuration_error(address):
    with pytest.raises(JudgmentError) as caught:
        SystemOneClient(base_url=address, api_key="", timeout=2)
    assert caught.value.cause == ErrorCause.CONFIG and not caught.value.retryable


@pytest.mark.parametrize("protocol,case", [("typesafe", "single"), ("typesafe", "multi"), ("typesafe", "box"),
                                           ("aliyun", "single"), ("aliyun", "multi")])
async def test_vision_wire_preserves_every_image_in_order(monkeypatch, protocol, case):
    import base64
    import json
    from email import policy
    from email.parser import BytesParser

    probe = probe_sample(case)
    original = [base64.b64decode(src.partition(",")[2]) for src in probe.images]
    cfg = _cfg(api_key="test-key", protocol=protocol, supports_vision=True, supports_box=protocol == "typesafe")
    monkeypatch.setattr(engine_mod, "load_config", lambda: cfg)

    def respond(request):
        assert request.headers["Authorization"] == "Bearer test-key"
        if protocol == "typesafe":
            assert request.headers["TypeSafe-Danger-Zone-Images"] == "true"
            message = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.content)
            parts = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                     for part in message.iter_parts()}
            assert next(iter(parts)) == "request"
            body = json.loads(parts.pop("request"))
            assert [parts[body["assets"][ref]["part"]] for ref in body["state"]["images"]] == original
            assert len(parts) == len(original)
        else:
            assert "TypeSafe-Danger-Zone-Images" not in request.headers
            body = json.loads(request.content)
            assert "assets" not in body
            images = [body["image"]] if len(original) == 1 else body["images"]
            assert [base64.b64decode(item["url"].partition(",")[2]) for item in images] == original
        assert body["questions"].keys() == probe.questions.keys()
        answers = {key: {"type": "choice", "choice": color, "confidence": 1,
                         "probabilities": {name: int(name == color) for name in ("red", "green", "blue")}}
                   for key, color in probe.colors.items()}
        if case == "box":
            answers = {"present": {"type": "noul", "noul": 1}, "target": {"type": "box", "confidence": None,
                       "box": {"left": .21, "right": .75, "top": .25, "bottom": .78}}}
        return httpx.Response(200, json={"model": cfg.model, "answers": answers})

    monkeypatch.setattr(client_mod, "async_network_client", lambda proxy_mode, **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kwargs))
    result = await JudgmentEngine().judge(probe.state, probe.questions, images=list(probe.images))
    assert result.protocol == protocol and not probe.error(result)


@pytest.mark.parametrize("state", ["", "  ", {}, []])
async def test_images_without_text_encode_a_valid_state_for_each_provider(state):
    sample = probe_sample("single")
    req = JudgmentRequest(state, sample.questions, sample.images)
    aliyun, _ = await req.encode("decision-model", "aliyun")
    assert aliyun["state"].strip() and "image" in aliyun
    jev, files = await req.encode("jev-latest", "typesafe")
    assert jev["state"] == {"images": list(jev["assets"])} and len(files) == 2


async def test_incompatible_models_skip_before_inference_and_visual_never_becomes_text(monkeypatch):

    from agent.judgment.catalog import update_catalog

    for pid, protocol in [("ali", "aliyun"), ("jev", "typesafe")]:
        update_catalog("save_provider", pid, {"name": pid, "protocol": protocol, "base_url": "https://test.invalid",
                       "models": {pid: {"model": pid, "supports_vision": True, "supports_box": pid == "jev"}}})
    update_catalog("set_priority", "", {"model_ids": ["ali", "jev"]})
    engine = JudgmentEngine()
    call = AsyncMock(return_value=_report(JudgmentSource.TYPESAFE))
    monkeypatch.setattr(engine, "_judge_native", call)
    fallback = AsyncMock(side_effect=AssertionError("image would be discarded"))
    monkeypatch.setattr(engine, "_judge_fallback", fallback)
    probe = probe_sample("box")
    await engine.judge(probe.state, probe.questions, images=list(probe.images))
    assert call.await_args.args[0].model_id == "jev"
    with pytest.raises(JudgmentError, match="Box"):
        await engine.judge(probe.state, probe.questions, model_id="ali", images=list(probe.images))
    call.assert_awaited_once()
    fallback.assert_not_awaited()


def test_native_limits_are_checked_per_candidate():
    levels = [str(i) for i in range(255)]
    request = JudgmentRequest("", parse_questions({"q": {"type": "score", "criteria": levels}}))
    request.require_support("aliyun", vision=False, box=False)
    with pytest.raises(JudgmentError, match="10"):
        request.require_support("typesafe", vision=False, box=False)
    batch = JudgmentRequest("", parse_questions({str(i): {"type": "noul", "instructions": "?"} for i in range(17)}))
    with pytest.raises(JudgmentError, match="16"):
        batch.require_support("aliyun", vision=False, box=False)
    batch.require_support("typesafe", vision=False, box=False)
    photos = JudgmentRequest("", _questions(), ("https://example.test/image",) * 5)
    with pytest.raises(JudgmentError, match="4"):
        photos.require_support("aliyun", vision=True, box=False)


@pytest.mark.parametrize("qid,bad", [
    ("q", {"noul": 1.8}), ("q", {"noul": True}), ("q", {"noul": -0.1}), ("q", {"noul": float("nan")}),
    ("s", {"score": 99}), ("s", {"confidence": 3}), ("s", {"probabilities": {"0": 0.1, "1": 0.1}}),
    ("s", {"legend": {"0": "wrong", "1": "high"}}), ("b", {"box": {"top": .4, "bottom": .2, "left": 0, "right": 1}}),
    ("b", {"confidence": -1}), ("b", {"box": {"top": 0, "bottom": 1, "left": 0, "right": 1.1}}),
])
def test_invalid_native_values_only_remove_the_affected_answer(qid, bad):
    questions = parse_questions({"q": {"type": "noul"}, "s": {"type": "score", "criteria": ["low", "high"]},
                                 "b": {"type": "box", "instructions": "Locate the target"}})
    raw = {"q": {"type": "noul", "noul": .8}, "s": {"type": "score", "score": 1, "confidence": 1,
           "probabilities": {"0": 0, "1": 1}, "legend": {"0": "low", "1": "high"}},
           "b": {"type": "box", "confidence": None, "box": {"top": 0, "bottom": 1, "left": 0, "right": 1}}}
    raw[qid].update(bad)
    answers, missing, _, _ = SystemOneClient._parse_response({"answers": raw}, questions)
    assert missing == [qid] and set(answers) == questions.keys() - {qid}


async def test_aliyun_url_passthrough_and_local_image_permission(monkeypatch):
    from agent.judgment import images as media

    source = "https://example.test/photo.png"
    req = JudgmentRequest("color?", _questions(), (source,))
    payload, parts = await req.encode("decision-model", "aliyun")
    assert payload["image"] == {"url": source} and not parts

    def denied(path):
        raise ValueError("outside workspace")

    monkeypatch.setattr(media, "resolve_workspace_path", denied)
    req = JudgmentRequest("color?", _questions(), ("outside.png",))
    with pytest.raises(JudgmentError, match="工作区"):
        await req.encode("jev-latest", "typesafe")
    assert SystemOneClient.resolve_endpoint("https://example.test", "aliyun") == "https://example.test/compatible-mode/v1/systemone"


@pytest.mark.parametrize("choice,probabilities,reason", [
    ("a", {"a": 1}, "缺失 1 项"),
    ("a", {"a": 1, "extra": 0}, "未知 1 项"),
    ("b", {"a": 0.9, "b": 0.1}, "选中项概率 0.1 小于最大概率 0.9"),
    ("a", {"a": 0.9, "b": 0.9}, "概率总和为 1.8"),
    ("absent", {"a": 1, "b": 0}, "选中项不在选项集合中"),
    ("a", {"a": float("nan"), "b": 0}, "概率须为 0~1 的有限数值"),
])
def test_native_client_rejects_inconsistent_choice_answers(
    choice: str, probabilities: dict[str, float], reason: str,
) -> None:
    questions = parse_questions({"route": {"type": "choice", "instructions": "Choose a route", "criteria": {"a": "A", "b": "B"}}})
    with pytest.raises(JudgmentError) as caught:
        SystemOneClient._parse_response({"request_id": "trace-123", "answers": {
            "route": {"type": "choice", "choice": choice, "probabilities": probabilities, "confidence": 1},
        }}, questions)
    assert caught.value.cause == ErrorCause.INTERNAL and caught.value.retryable
    assert reason in str(caught.value) and "trace-123" in str(caught.value)


@pytest.mark.parametrize("values,valid", [
    ([0.33, 0.33, 0.33], True),
    ([0.35, 0.33, 0.33], True),
    ([0.94, 0.05, 0], True),
    ([0.17] * 6, True),
    ([0.14] * 7, True),
    ([0.33, 0.33, 0.32], False),
    ([0.174] * 6, False),
    ([0.01] * 120, False),
    ([0] * 255, False),
    ([1, 1, 1], False),
])
def test_choice_rounding_tolerance_preserves_raw_probabilities(values, valid):
    options = {str(i): value for i, value in enumerate(values)}
    questions = parse_questions({"target": {"type": "choice", "instructions": "Choose", "criteria": dict.fromkeys(options)}})
    payload = {"answers": {"target": {"type": "choice", "choice": "0", "probabilities": options, "confidence": 0.5}}}
    if not valid:
        with pytest.raises(JudgmentError, match="概率总和"):
            SystemOneClient._parse_response(payload, questions)
        return
    answers, missing, _, _ = SystemOneClient._parse_response(payload, questions)
    assert not missing
    answer = answers["target"]
    assert answer.probabilities == options
    assert answer.selected_probability(options) == values[0]


@pytest.mark.parametrize("invalid", [None, {"choice": "a", "confidence": 1, "probabilities": {"a": 1}}])
async def test_partial_native_answers_preserve_model_availability(monkeypatch, invalid):
    cfg = _cfg(api_key="test-key", model_id="decision", model="decision-model-preview")
    monkeypatch.setattr(engine_mod, "load_config", lambda: cfg)
    questions = parse_questions({
        "valid": {"type": "noul", "instructions": "有用吗？"},
        "target": {"type": "choice", "instructions": "选一个", "criteria": {"a": "A", "b": "B"}},
    })
    requests = []
    messages = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={
            "request_id": "batch-trace", "model": cfg.model, "usage": {"input_tokens": 123},
            "answers": {"valid": {"noul": 0.8}, "target": invalid},
        })

    monkeypatch.setattr(client_mod, "async_network_client", lambda proxy_mode, **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    monkeypatch.setattr(client_mod, "log", lambda message, *args, **kwargs: messages.append(message))
    for _ in range(2):
        report = await JudgmentEngine().judge("private state", questions, native_only=True)
        assert set(report.answers) == {"valid"} and report.missing == ["target"]
        assert report.usage.input_tokens == 123 and report.usage.output_tokens == 0
        assert judgment_health.snapshot()["decision"]["status"] == "ready"
        assert judgment_health.snapshot()["decision"]["retry_at"] == 0
    assert len(requests) == 2 and len(messages) == 2
    assert all("batch-trace" in message and "target" in message for message in messages)
    assert all("private state" not in message and "test-key" not in message for message in messages)


async def test_no_key_no_fallback_config_error(
    engine: JudgmentEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_mod, "load_config", lambda: _cfg(fallback_enabled=False))
    with pytest.raises(JudgmentError) as exc_info:
        await engine.judge("state", _questions())
    assert exc_info.value.cause == ErrorCause.CONFIG
