"""dedup 判断平台迁移路径测试：判断段映射 / 置信度门 / 合成段 / 失败语义。"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.judgment import client as judgment_client
from agent.judgment import engine as judgment_engine
from agent.judgment.catalog import update_catalog
from agent.judgment.health import judgment_health
from agent.judgment.types import (
    ChoiceAnswer,
    JudgmentError,
    JudgmentReport,
    JudgmentSource,
)
from agent.llm.types import ChatResult
from agent.memory import dedup
from agent.memory.memory_types import MemoryEntry, MemoryType
from core.tool_errors import ErrorCause


def _entry(entry_id: int, content: str) -> MemoryEntry:
    return MemoryEntry(
        id=entry_id,
        memory_type=MemoryType.SEMANTIC,
        content=content,
        timestamp=time.time(),
    )


class _FakeEngine:
    """引擎替身：返回预置答案，记录收到的 state/questions。"""

    def __init__(self, answers: Dict[str, Any]) -> None:
        self._answers = answers
        self.seen_questions: Dict[str, Any] = {}
        self.seen_state: Any = None

    async def judge(self, state: Any, questions: Dict[str, Any], **kwargs: Any) -> JudgmentReport:
        self.seen_state = state
        self.seen_questions = questions
        return JudgmentReport(answers=self._answers, source=JudgmentSource.TYPESAFE, model="jev-test")


def _relation(choice: str, confidence: float = 1.0) -> ChoiceAnswer:
    options = list(dedup._RELATION_CRITERIA)
    return ChoiceAnswer(
        choice=choice,
        probabilities={opt: (1.0 if opt == choice else 0.0) for opt in options},
        confidence=confidence,
    )


def _target(choice: str, confidence: float = 1.0) -> ChoiceAnswer:
    return ChoiceAnswer(choice=choice, probabilities={choice: 1.0}, confidence=confidence)


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    answers: Dict[str, Any],
    *,
    synthesized: str = "合并后的记忆文本",
) -> _FakeEngine:
    engine = _FakeEngine(answers)
    monkeypatch.setattr(dedup, "get_judgment_engine", lambda: engine)
    monkeypatch.setattr(dedup, "light_llm", _FakeLight(synthesized))
    return engine


class _FakeLight:
    """light_llm 替身：返回预置合成文本；None 模拟合成失败。"""

    def __init__(self, text: Optional[str]) -> None:
        self._text = text
        self.prompts: List[str] = []

    async def __call__(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if self._text is None:
            raise RuntimeError("合成失败")
        return self._text


_CANDIDATES = [_entry(1, "住在杭州西湖区"), _entry(2, "喜欢下雨天")]


class TestQuestionShape:
    async def test_complete_candidates_preserve_tail_facts_and_recording_date(self, monkeypatch) -> None:
        engine = _patch(monkeypatch, {"relation": _relation("novel")})
        entry = _entry(1, "蓝鸢项目运行说明。" * 40 + "唯一发布负责人是林舟，不能自动发布。")
        entry.tags = ["project:蓝鸢", "user:qq:1"]
        await dedup.judge_write("发布负责人改为许岚。", [entry], tags=["project:蓝鸢"])
        candidate = engine.seen_state["candidates"][0]
        assert candidate["content"] == entry.content
        assert candidate["tags"] == entry.tags
        assert candidate["recorded_at"] == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.timestamp))
        assert "完整正文" in engine.seen_questions["target"].instructions

    async def test_questions_cover_all_judgments(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _patch(monkeypatch, {"relation": _relation("novel")})

        await dedup.judge_write("新事实", _CANDIDATES)

        assert set(engine.seen_questions) == {"relation", "target"}
        # 结构化 state：新记忆 + 候选快照（序号标识，不暴露真实 id）
        assert engine.seen_state["new_memory"] == "新事实"
        assert [c["seq"] for c in engine.seen_state["candidates"]] == ["1", "2"]
        # target 选项含候选序号与 none 兜底
        target_q = engine.seen_questions["target"]
        assert set(target_q.criteria) == {"1", "2", "none"}


class TestSeqMapping:
    async def test_real_ids_hidden_and_mapped_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        big_candidates = [_entry(1001, "住在杭州西湖区"), _entry(2042, "喜欢下雨天")]
        engine = _patch(
            monkeypatch,
            {
                "relation": _relation("evolution"),
                "target": _target("2"),
            },
        )

        decision = await dedup.judge_write("搬到了杭州滨江区", big_candidates)

        # 题面与 state 只出现 1..N 序号，真实长 id 不暴露给判断模型
        assert set(engine.seen_questions) == {"relation", "target"}
        assert set(engine.seen_questions["target"].criteria) == {"1", "2", "none"}
        for question in engine.seen_questions.values():
            assert "1001" not in str(question.instructions)
            assert "2042" not in str(question.instructions)
        for preview in engine.seen_state["candidates"]:
            assert "id" not in preview
        # 序号裁决映射回真实 id
        assert decision["action"] == "update"
        assert decision["target_id"] == 2042


class TestActionMapping:
    async def test_novel_to_store_without_synthesis(self, monkeypatch: pytest.MonkeyPatch) -> None:
        light = _FakeLight("不应被调用")
        engine = _FakeEngine({"relation": _relation("novel")})
        monkeypatch.setattr(dedup, "get_judgment_engine", lambda: engine)
        monkeypatch.setattr(dedup, "light_llm", light)

        decision = await dedup.judge_write("全新事实", _CANDIDATES)

        assert decision == {"action": "store"}
        assert light.prompts == []  # store 热路径零 LLM 调用

    async def test_covered_to_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch(monkeypatch, {"relation": _relation("covered"), "target": _target("1")})

        decision = await dedup.judge_write("喜欢下雨天", _CANDIDATES)
        assert decision == {"action": "skip", "target_id": 1, "expected_version": _CANDIDATES[0].version}

    async def test_evolution_to_update(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch(
            monkeypatch,
            {
                "relation": _relation("evolution"),
                "target": _target("1"),
            },
        )

        decision = await dedup.judge_write("搬到了杭州滨江区", _CANDIDATES)

        assert decision["action"] == "update"
        assert decision["target_id"] == 1
        assert decision["content"] == "合并后的记忆文本"
        assert decision["expected_version"] == _CANDIDATES[0].version

    async def test_unknown_relation_choice_stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 判断面已收窄为三选一：体系外的关系选项回退为直接写入
        _patch(
            monkeypatch,
            {
                "relation": ChoiceAnswer(choice="fragments", probabilities={}, confidence=1.0),
            },
        )

        decision = await dedup.judge_write("在杭州西湖区喜欢听雨", _CANDIDATES)
        assert decision == {"action": "store"}


def _mock_review(monkeypatch: pytest.MonkeyPatch, target: dict[str, Any] | None = None) -> AsyncMock:
    chat = AsyncMock(return_value=ChatResult(content=json.dumps({"answers": {
        "relation": _relation("covered").model_dump(), "target": target or _target("2").model_dump(),
    }})))
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: SimpleNamespace(chat_with_fallback=chat))
    return chat


class TestConservativeFallbacks:
    @pytest.mark.parametrize("answers,enabled,review,action", [
        (None, True, True, "skip"),
        ({}, True, True, "skip"),
        ({"relation": _relation("covered", 0.1)}, True, True, "skip"),
        ({"relation": _relation("evolution"), "target": _target("none")}, True, True, "skip"),
        ({"relation": _relation("evolution"), "target": _target("1", 0.05)}, True, True, "skip"),
        ({"relation": _relation("covered", 0.1)}, False, False, "store"),
        ({"relation": _relation("evolution"), "target": _target("none")}, False, False, "store"),
        ({"relation": _relation("evolution"), "target": _target("1", 0.05)}, False, False, "store"),
        ({"retention": _target("execution_only")}, True, False, "skip"),
    ])
    async def test_review_only_when_needed(
        self, monkeypatch: pytest.MonkeyPatch, answers: dict[str, ChoiceAnswer] | None,
        enabled: bool, review: bool, action: str,
    ) -> None:
        cfg = replace(
            judgment_engine.load_config(), base_url="" if answers is None else "https://test.invalid",
            fallback_enabled=enabled, fallback_models=(), fallback_model="",
        )
        monkeypatch.setattr(judgment_engine, "load_config", lambda: cfg)
        native = AsyncMock(return_value=JudgmentReport(answers=answers or {}, source=JudgmentSource.TYPESAFE))
        if answers == {}:
            native.side_effect = JudgmentError("offline", cause=ErrorCause.NETWORK, retryable=True)
        monkeypatch.setattr(dedup.get_judgment_engine(), "_judge_native", native)
        chat = _mock_review(monkeypatch)
        merge = AsyncMock()
        monkeypatch.setattr(dedup, "light_llm", merge)
        decision = await dedup.judge_write("喜欢下雨天", _CANDIDATES, task_result="retention" in (answers or {}))
        assert native.await_count == int(answers is not None)
        assert chat.await_count == int(review)
        assert decision["action"] == action
        assert decision.get("target_id") == (2 if review else None)
        merge.assert_not_awaited()

    @pytest.mark.parametrize("target", [
        {"probabilities": {"1": 0.5, "2": 0.5}},
        {"choice": "1", "probabilities": {"1": 0.1, "2": 0.9}},
        {"choice": "none", "probabilities": {"none": 1}},
    ])
    async def test_inconclusive_review_never_picks_an_arbitrary_target(
        self, monkeypatch: pytest.MonkeyPatch, target: dict[str, Any],
    ) -> None:
        chat = _mock_review(monkeypatch, target)
        assert await dedup.judge_write("喜欢下雨天", _CANDIDATES) == {"action": "store"}
        chat.assert_awaited_once()

    @pytest.mark.parametrize(
        "relation,valid_target,action,review",
        [
            ("novel", False, "store", False),
            ("novel", True, "store", False),
            ("covered", True, "skip", False),
            ("covered", False, "skip", True),
            ("evolution", False, "skip", True),
            ("evolution", True, "update", False),
        ],
    )
    async def test_native_batch_does_not_use_invalid_update_target(
        self,
        monkeypatch: pytest.MonkeyPatch,
        relation: str,
        valid_target: bool,
        action: str,
        review: bool,
    ) -> None:
        update_catalog(
            "save_provider",
            "bailian",
            {
                "name": "Bailian",
                "base_url": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                "models": {"decision": {"model": "decision-model-preview"}},
            },
        )
        update_catalog("set_default", "decision")
        requests: list[httpx.Request] = []
        light = _FakeLight("合并后的记忆文本")
        monkeypatch.setattr(dedup, "light_llm", light)
        chat = _mock_review(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            payload = json.loads(request.content)
            assert request.url.path == "/compatible-mode/v1/systemone"
            assert payload["model"] == "decision-model-preview"
            assert set(payload["questions"]["target"]["criteria"]) == {"1", "2", "none"}
            return httpx.Response(
                200,
                json={
                    "request_id": "dedup-trace",
                    "model": "decision-model-preview",
                    "usage": {"input_tokens": 80},
                    "answers": {
                        "relation": _relation(relation).model_dump(),
                        "target": {
                            "choice": "1",
                            "confidence": 1,
                            "probabilities": {"1": 1, "2": 0, "none": 0} if valid_target else {"1": 1},
                        },
                    },
                },
            )

        monkeypatch.setattr(
            judgment_client,
            "async_network_client",
            lambda proxy_mode, **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                **kwargs,
            ),
        )
        decision = await dedup.judge_write("新事实", _CANDIDATES)
        assert decision["action"] == action
        assert len(requests) == 1
        assert len(light.prompts) == int(action == "update")
        assert chat.await_count == int(review)
        if review:
            assert chat.await_args.kwargs["purpose"] == "judgment_fallback_model/写入去重"
        if action != "store":
            assert decision["target_id"] == (2 if review else 1)
        assert judgment_health.snapshot()["decision"]["status"] == "ready"

    async def test_synthesis_failure_stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch(
            monkeypatch,
            {
                "relation": _relation("evolution"),
                "target": _target("1"),
            },
            synthesized=None,
        )

        decision = await dedup.judge_write("搬到了杭州滨江区", _CANDIDATES)
        assert decision == {"action": "store"}

    async def test_engine_failure_stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Down:
            async def judge(self, state: Any, questions: Dict[str, Any], **kwargs: Any) -> JudgmentReport:
                raise JudgmentError("通道不可用", cause=ErrorCause.NETWORK, retryable=True)

        monkeypatch.setattr(dedup, "get_judgment_engine", lambda: _Down())

        decision = await dedup.judge_write("任何内容", _CANDIDATES)
        assert decision == {"action": "store"}

    async def test_no_candidates_stores(self) -> None:
        decision = await dedup.judge_write("任何内容", [])
        assert decision == {"action": "store"}
