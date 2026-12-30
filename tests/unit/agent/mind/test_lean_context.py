"""任务精简上下文（lean）测试：环境注入块剥离 + 永久记忆保留 + 不跑召回。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as SN
from unittest.mock import AsyncMock

import pytest

from agent.context.preparation import ContextPreparation
from agent.mind.recall import inputs as recall_inputs
from agent.mind.recall.coordinator import prepare_recollection
from agent.mind.recall.inputs import Recollection


@pytest.mark.asyncio
async def test_only_current_named_task_routes_to_its_receipts(tmp_path, monkeypatch):
    import json

    from agent.context.inputs import RecollectionInputs
    from agent.memory.recall_policy import RecallPolicy
    from agent.messages import MessageAssistant, MessageUser
    from agent.task.registry import TaskRegistry

    for name in ("audit_batch", "mail_batch"):
        (tmp_path / f"{name}.json").write_text(json.dumps({"name": name, "prompt": "核对材料"}), "utf8")
    mind = _fake_mind()
    mind.heartbeat_engine = SN(task_registry=TaskRegistry(tmp_path))
    mind.context.preparation.build_recollection = AsyncMock(return_value=[])
    prior = [{"role": "user", "content": "audit_batch"}]
    for text, level, tags, lean, expected in (
        ("请查audit_batch。", "deep", (), False, True), ("audit_batch.", "fast", (), False, True),
        ("audit_batch 与 mail_batch", "deep", (), False, False), ("查 ./audit_batch/a.txt", "deep", (), False, False),
        ("再查其他记录", "deep", (), False, False), ("audit_batch", "off", (), False, False),
        ("audit_batch", "fast", ("topic:other",), False, False), ("audit_batch", "deep", (), True, False),
    ):
        inputs = RecollectionInputs(recall_notice="原召回说明", recall_level=level)
        mind.recollection = SN(collect=AsyncMock(return_value=inputs))
        monkeypatch.setattr("agent.mind.recall.coordinator.current_recall_policy", lambda _, policy=RecallPolicy(level=level, tags=tags): policy)
        await prepare_recollection(mind, prior, MessageUser(uid="u", adapter_key="webui", text_content=text), lean=lean)
        assert inputs.recall_notice.startswith("原召回说明")
        assert ('task_history(task_name="audit_batch")' in inputs.recall_notice) == expected

        target = MessageAssistant(uid="u", adapter_key="webui")
        target._reply_input_ids = frozenset({2})
        inputs.recall_notice = ""
        history = [{"role": "user", "content": "mail_batch", "_source": {"origin": "conversation", "id": 1}},
                   {"role": "user", "content": text, "_source": {"origin": "conversation", "id": 2}}]
        await prepare_recollection(mind, history, target, lean=lean)
        assert ('task_history(task_name="audit_batch")' in inputs.recall_notice) == expected
        target._reply_input_ids = frozenset()
        inputs.recall_notice = ""
        await prepare_recollection(mind, history, target, lean=lean)
        assert "task_history" not in inputs.recall_notice


class _FileCache:
    """记录 get_or_load 调用（按构建函数名），返回罐头值。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_or_load(self, path: str, build, *, dependencies=()):  # noqa: ANN001, ANN202
        self.calls.append(getattr(build, "__name__", str(build)))
        return ("罐头", False)


def _fake_mind(pins_text: str = "") -> SN:
    retriever = SN(
        load_permanent_pins=AsyncMock(return_value=[{"id": 1}] if pins_text else []),
        format_results=AsyncMock(
            return_value=[{"role": "system", "content": pins_text}] if pins_text else []
        ),
    )
    mind = SN(
        char=SN(get_personality_msg=lambda: [{"content": "人格"}]),
        recollection=Recollection(retriever=retriever, memory_store=None, skills=SN(), config=SN(),
                                 pfc=SN(), conversation_data=SN(), embedder=SN()),
        models=SN(llm=None, llm_manager=SN(get_models_summary=lambda: "models")),
        context=SN(
            stable_tools_snapshot=lambda summary, vision: ("fp", "工具块"),
            build_persona_block=lambda parts, guide: "人设块",
        ),
    )
    mind.context.preparation = ContextPreparation(mind.context)
    mind.context.preparation._file_cache = _FileCache()
    return mind



class TestLeanLayeredPrompts:
    async def test_skills_note_refreshes_static_guide_without_editing_main_note(self, tmp_path, monkeypatch):
        from agent.context.prompt_layers import FileLayerCache
        from agent.memory import notes
        monkeypatch.setattr(notes, "_memory_dir", tmp_path)
        notes.get_notes_path().write_text("# guide", encoding="utf-8")
        mind = _fake_mind()
        prepare = mind.context.preparation
        prepare._file_cache = FileLayerCache()
        mind.context.build_persona_block = lambda parts, guide: guide
        for version in ("first guide", "other guide"):
            notes.write_note_snapshot("memory/skills.md", version)
            result = await prepare.build_layers(["人格"], "scope", "models", "", lean=True)
            assert version in result[0]
        notes.get_skills_note_path().unlink()
        result = await prepare.build_layers(["人格"], "scope", "models", "", lean=True)
        assert result[0] == "# guide"

    async def test_lean_context_keeps_only_pins(self, monkeypatch) -> None:
        """lean：context 层只含永久记忆块，不读便签/文件索引/状态区块。"""
        mind = _fake_mind("[系统注入·永久记忆] 语音教导")
        monkeypatch.setattr("agent.context.preparation.build_file_index_block",
                            lambda: pytest.fail("lean context scanned the note directory"))
        (_, _, context_text, _, _, _, status_text, heartbeat_text) = (
            await mind.context.preparation.build_layers(
                ["人格"], "user_lean:test", "models", "[系统注入·永久记忆] 语音教导", lean=True,
            )
        )
        assert "语音教导" in context_text
        assert status_text == ""
        assert heartbeat_text == ""
        # 便签/索引/状态均未加载（静态指南属 stable 人设块，正常加载）
        assert "build_dynamic_notes" not in mind.context.preparation._file_cache.calls
        assert "build_memory_status_block" not in mind.context.preparation._file_cache.calls
        assert "build_heartbeat_status_block" not in mind.context.preparation._file_cache.calls

    async def test_lean_without_pins_has_no_context_block(self) -> None:
        """lean 且无永久记忆：不注入空便签提示，context 层整体缺省。"""
        mind = _fake_mind()
        (_, _, context_text, _, _, _, status_text, heartbeat_text) = (
            await mind.context.preparation.build_layers(["人格"], "user_lean:test", "models", "", lean=True)
        )
        assert context_text == ""
        assert status_text == ""
        assert heartbeat_text == ""

    async def test_full_mode_loads_notes_and_status(self, tmp_path, monkeypatch) -> None:
        """非 lean：便签/索引/状态正常加载（回归保护）。"""
        mind = _fake_mind()
        from agent.memory import notes
        monkeypatch.setattr(notes, "_memory_dir", tmp_path)
        (tmp_path / "project.md").write_text("guide", encoding="utf-8")
        (_, _, context_text, _, _, _, status_text, heartbeat_text) = (
            await mind.context.preparation.build_layers(["人格"], "user_lean:test", "models", "", lean=False)
        )
        assert "build_dynamic_notes" in mind.context.preparation._file_cache.calls
        assert "memory/project.md" in context_text
        assert status_text == "罐头"
        assert heartbeat_text == "罐头"
        assert context_text  # 空便签提示或内容拼接，非空


class TestLeanRecollection:
    @pytest.mark.parametrize("summary_state", ["ready", "slow", "error", "without_jev"])
    async def test_route_reuses_summary_without_another_model_or_storage_read(self, monkeypatch, summary_state):
        from agent.config import MindConfig
        from agent.judgment import JudgmentReport, JudgmentSource
        from agent.judgment.engine import JudgmentEngine
        from agent.memory import recall_routing
        from agent.memory.recall_policy import recall_turn
        from agent.messages import MessageUser
        from core.config import ConfigManager

        mind = _fake_mind()
        release = asyncio.Event()
        ConfigManager.set("memory_recall_route_timeout", .1 if summary_state == "slow" else 5)
        judge = AsyncMock(return_value=JudgmentReport(source=JudgmentSource.TYPESAFE, answers={}))
        monkeypatch.setattr(JudgmentEngine, "judge", judge)
        if summary_state != "without_jev":
            monkeypatch.setattr(recall_routing, "load_config", lambda: SN(
                enabled=True, native_configured=True, timeout=5, model="test"))
        if summary_state == "slow":
            async def early_timeout(futures, *, timeout):
                # asyncio 计时器可在时钟精度内提前唤醒，返回未完成即表示等待已超时。
                return set(), set(futures)
            monkeypatch.setattr(recall_routing.asyncio, "wait", early_timeout)

        async def read_summary(message):
            if summary_state in {"slow", "without_jev"}:
                await release.wait()
            if summary_state == "error":
                raise RuntimeError("summary unavailable")
            return {"summary": "prior verified constraints"}

        async def search_history(*args, **kwargs):
            release.set()
            return [{"id": 1, "role": "user", "content": "相关频道历史", "score": .95, "ts_ns": 1}]

        data = SN(can_search_vectors=True, get_conversation_summary=AsyncMock(side_effect=read_summary),
                  related_conversation_scopes=AsyncMock(return_value=[("user", "qq:linked")]),
                  search_conversation_vector=AsyncMock(side_effect=search_history))
        mind.recollection.conversation_data = data
        mind.recollection.pfc = SN(channel_snapshots={})
        mind.recollection.config = MindConfig()
        mind.recollection.embedder = SN(available=True, embed_query=AsyncMock(return_value=[1.0]))
        mind.recollection.retriever.recall_split = AsyncMock(return_value=([], []))
        mind.recollection.retriever.load_relation_snippets = AsyncMock(return_value=[])
        monkeypatch.setattr(recall_inputs, "match_skills", AsyncMock(return_value=[]))
        query = "查询之前讨论的项目设计约定"
        message = MessageUser(uid="shared", adapter_key="webui", text_content=query)
        async with recall_turn(message.entity_scope), asyncio.timeout(2):
            result = await mind.recollection.collect([{"role": "user", "content": query}], message,
                                                     scope=message.entity_scope, adapter="webui", lean=False)
        if summary_state in {"slow", "without_jev"}:
            judge.assert_not_awaited()
        else:
            judge.assert_awaited_once()
            assert judge.await_args.args[0]["summary"] == ("prior verified constraints" if summary_state == "ready" else "")
        mind.recollection.retriever.recall_split.assert_awaited_once()
        assert result.recall_level == "deep" and "相关频道历史" in result.cross_channel[0]["content"]
        assert result.summary == (None if summary_state == "error" else {"summary": "prior verified constraints"})
        data.get_conversation_summary.assert_awaited_once_with(message)

    async def test_cancellation_reaps_borrowed_summary_and_does_not_start_route(self, monkeypatch):
        from agent.memory import recall_routing
        from agent.memory.recall_policy import recall_turn
        from agent.messages import MessageUser

        mind = _fake_mind()
        entered, closed = asyncio.Event(), asyncio.Event()

        async def summary(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        mind.recollection.conversation_data = SN(get_conversation_summary=summary)
        mind.recollection.embedder = SN(embed_query=AsyncMock(return_value=[1.0]))
        judge = AsyncMock()
        monkeypatch.setattr(recall_routing, "load_config", lambda: SN(
            enabled=True, native_configured=True, timeout=5, model="test"))
        monkeypatch.setattr(recall_routing, "get_judgment_engine", lambda: SN(judge=judge))
        message = MessageUser(uid="shared", adapter_key="telegram", text_content="resume")
        async with recall_turn(message.entity_scope):
            task = asyncio.create_task(mind.recollection.collect([{"role": "user", "content": "resume"}], message,
                                       scope=message.entity_scope, adapter="telegram", lean=False))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert closed.is_set()
        judge.assert_not_awaited()

    async def test_unused_vector_prefetch_does_not_hold_the_turn(self, monkeypatch):
        from agent.memory.recall_policy import RecallPolicy

        started, closed = asyncio.Event(), asyncio.Event()

        async def embed(query):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def route(*args, **kwargs):
            await started.wait()
            return RecallPolicy(level="off", background=False), ""

        mind = _fake_mind()
        mind.recollection.retriever = None
        mind.recollection.embedder = SN(embed_query=embed)
        monkeypatch.setattr("agent.memory.recall_routing.route_recall", route)
        monkeypatch.setattr(recall_inputs, "match_skills", AsyncMock(return_value=[]))
        async with asyncio.timeout(1):
            result = await mind.recollection.collect(
                [{"role": "user", "content": "只依据当前消息"}], None, scope="", adapter="", lean=False,
            )
        assert result.recall_level == "off" and closed.is_set()

    async def test_route_and_shared_vector_are_prepared_concurrently(self, monkeypatch):
        from agent.memory.recall_policy import RecallPolicy

        mind = _fake_mind()
        started = asyncio.Event()

        async def embed(query):
            started.set()
            return [1.0]

        async def route(conversation, scope, **kwargs):
            await asyncio.wait_for(started.wait(), timeout=1)
            return RecallPolicy(), ""

        mind.recollection.embedder = SN(embed_query=embed)
        mind.recollection.retriever.recall_split = AsyncMock(return_value=([], []))
        mind.recollection.retriever.load_relation_snippets = AsyncMock(return_value=[])
        monkeypatch.setattr("agent.memory.recall_routing.route_recall", route)
        monkeypatch.setattr(recall_inputs, "recall_cross_channel", AsyncMock(return_value=[]))
        monkeypatch.setattr(recall_inputs, "match_skills", AsyncMock(return_value=[]))
        await asyncio.wait_for(mind.recollection.collect(
            [{"role": "user", "content": "请从历史中检索项目设计"}], None, scope="", adapter="", lean=False), timeout=2)

    @pytest.mark.parametrize("level", ["off", "tags", "fast"])
    async def test_skill_matching_is_independent_of_memory_level(self, monkeypatch, level) -> None:
        from agent.memory.recall_policy import RecallPolicy, recall_options

        mind = _fake_mind()
        mind.recollection.embedder = SN(embed_query=AsyncMock(return_value=[1.0]))
        mind.recollection.retriever.load_relation_snippets = AsyncMock(return_value=[])
        matched, release = asyncio.Event(), asyncio.Event()

        async def local(*args, **kwargs):
            await release.wait()
            return [], []

        async def skills(_mind, query, *, planned_queries, query_vec_task, **kwargs):
            assert "部署" in query
            assert planned_queries == []
            assert await query_vec_task == [1.0]
            matched.set()
            return [{"content": "部署技能候选"}]

        monkeypatch.setattr("agent.memory.recall_fast.recall_local", local)
        monkeypatch.setattr(recall_inputs, "match_skills", skills)
        with recall_options(RecallPolicy(level=level)):
            task = asyncio.create_task(mind.recollection.collect(
                [{"role": "user", "content": "帮我检查部署配置是否正确"}], None,
                scope="", adapter="", lean=False,
            ))
            try:
                await asyncio.wait_for(matched.wait(), timeout=2)
                assert not task.done()
            finally:
                release.set()
                result = await task
        assert result.skills == [{"content": "部署技能候选"}]

    async def test_lean_skips_all_recall_paths(self, monkeypatch) -> None:
        """精简上下文不 embed、不召回，环境注入位全空。"""
        mind = _fake_mind("永久")
        mind.recollection.embedder = SN(
            embed_query=AsyncMock(side_effect=AssertionError("lean 不应 embed"))
        )
        mind.recollection.retriever.recall_split = AsyncMock(
            side_effect=AssertionError("lean 不应召回")
        )
        monkeypatch.setattr(recall_inputs, "extract_related_scopes", lambda conv, scope: [])
        mind.context.preparation.build_layers = AsyncMock(
            return_value=("p", "t", "c", True, True, True, "", "")
        )
        mind.context.build_llm_context = AsyncMock(
            return_value=[{"role": "system", "content": "x"}]
        )

        msgs = await prepare_recollection(mind, [], None, lean=True)

        assert msgs == [{"role": "system", "content": "x"}]
        kwargs = mind.context.build_llm_context.call_args.kwargs
        assert kwargs["memory_msgs"] == []
        assert kwargs["profile_msgs"] == []
        assert kwargs["relation_msgs"] == []
        assert kwargs["status_text"] == ""
        assert kwargs["heartbeat_text"] == ""
        assert "hub_text" not in kwargs
        assert mind.context.preparation.build_layers.call_args.kwargs["lean"] is True


@pytest.mark.parametrize("group", [False, True])
async def test_context_reads_overlap_and_skills_only_wait_for_plan(monkeypatch, group) -> None:
    mind = _fake_mind()
    deadlines = {}
    monkeypatch.setattr("core.config.get_config_float", lambda key, default=0: default)
    monkeypatch.setattr("agent.memory.recall_policy.get_config_bool", lambda key, default: default)
    read_supplement = recall_inputs.read_supplement

    async def observe_deadline(read, deadline, default, label):
        deadlines[label] = deadline
        return await read_supplement(read, deadline, default, label)

    monkeypatch.setattr(recall_inputs, "read_supplement", observe_deadline)
    started = {key: asyncio.Event() for key in ("embed", "memory", "relations", "summary", "skills", "cross")}
    release_vector, release_cross, release_memory = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def embed(query):
        started["embed"].set()
        await release_vector.wait()
        return [1.0]

    async def recall(tail, *, query_vec_task, plan_ready, **kwargs):
        deadlines["memory"] = kwargs["deadline"]
        assert tail == [{"role": "user", "content": query}]
        started["memory"].set()
        assert await asyncio.shield(query_vec_task) == [1.0]
        plan_ready.set_result(["复用计划"])
        await release_memory.wait()
        return [{"content": "画像"}], [{"content": "记忆"}]

    async def skills(_mind, query, *, query_vec_task, planned_queries, **kwargs):
        deadlines["skills"] = kwargs["deadline"]
        assert "internal" not in query
        assert planned_queries == ["复用计划"]
        assert await query_vec_task == [1.0]
        started["skills"].set()
        return [{"content": "技能"}]

    async def cross(*args, query_vec_task, user_scope, **kwargs):
        assert args[0] == [{"role": "user", "content": query}]
        assert user_scope == "user_qq:1"
        assert await asyncio.shield(query_vec_task) == [1.0]
        started["cross"].set()
        await release_cross.wait()
        return [{"content": "跨频道"}]

    async def read(key, value):
        started[key].set()
        return value

    mind.recollection.embedder = SN(embed_query=AsyncMock(side_effect=embed))
    mind.recollection.retriever.recall_split = recall
    mind.recollection.retriever.load_relation_snippets = lambda scopes: read("relations", [{"content": "关系"}])
    monkeypatch.setattr(recall_inputs, "extract_related_scopes", lambda *args: [])
    monkeypatch.setattr(recall_inputs, "extract_scopes_from_anything", lambda *args: [])
    monkeypatch.setattr(recall_inputs, "match_skills", skills)
    monkeypatch.setattr(recall_inputs, "recall_cross_channel", cross)
    mind.recollection.memory_store = SN(can_search_vectors=True)
    mind.recollection.conversation_data = SN(get_conversation_summary=lambda anything: read("summary", {"summary": "摘要"}))
    monkeypatch.setattr("agent.memory.self_profile.load_self_profile", AsyncMock(return_value=None))
    monkeypatch.setattr("agent.memory.self_profile.render_self_profile_block", lambda _, focus: "自身")
    monkeypatch.setattr("agent.memory.reflection_lifecycle.load_confirmed_block", AsyncMock(return_value="确认"))
    monkeypatch.setattr("agent.memory.reflection_lifecycle.load_verification_block", AsyncMock(return_value="求证"))
    query = ("[channel:qq][group_id:100][uid:1]" if group else "") + "帮我查询之前记录的详细项目设计方案"
    task = asyncio.create_task(mind.recollection.collect(
        [{"role": "user", "content": query},
               *({"role": "tool", "content": "internal result"} for _ in range(12)),
               {"role": "assistant", "content": "internal thought", "_layer": "provider"}],
        SN(uid=0 if group else "1"),
        scope="group_qq:100" if group else "user_qq:1", adapter="qq", lean=False,
    ))
    try:
        async with asyncio.timeout(2):
            await asyncio.gather(*(started[key].wait() for key in ("embed", "memory", "relations", "summary")))
            assert not task.done()
            release_vector.set()
            await asyncio.gather(started["skills"].wait(), started["cross"].wait())
            assert not task.done()
            release_cross.set()
            assert not task.done()
            release_memory.set()
            result = await task
        assert result.profile_blocks == ["自身", "确认", "求证"]
        assert result.memories == [{"content": "记忆"}]
        assert result.skills == [{"content": "技能"}]
        assert result.cross_channel == [{"content": "跨频道"}]
        assert result.summary == {"summary": "摘要"}
        assert deadlines["skills"] == deadlines["技能匹配"]
        assert deadlines["关系网络"] <= deadlines["skills"] < deadlines["memory"]
        assert deadlines["memory"] - deadlines["关系网络"] == pytest.approx(30.0)
        mind.recollection.embedder.embed_query.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stalled", ["summary", "pins"])
async def test_lean_recall_bounds_slow_reader_and_preserves_other_material(stalled, monkeypatch):
    mind = _fake_mind("固定规则")
    inputs = mind.recollection
    closed = asyncio.Event()

    async def slow(*args):
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(recall_inputs, "recall_timeout_seconds", lambda **kwargs: .05)
    monkeypatch.setattr(recall_inputs, "extract_scopes_from_anything", lambda *args: [])
    inputs.conversation_data = SN(get_conversation_summary=AsyncMock(return_value={"summary": "历史摘要"}))
    if stalled == "pins":
        inputs.retriever.load_permanent_pins = slow
    else:
        inputs.conversation_data.get_conversation_summary = slow
    result = await asyncio.wait_for(inputs.collect([], SN(), scope="", adapter="", lean=True), 3)
    assert closed.is_set()
    assert ("固定规则" in str(result.memories)) == (stalled == "summary")
    assert ("历史摘要" in str(result.summary)) == (stalled == "pins")


async def test_optional_relation_timeout_preserves_completed_local_evidence(monkeypatch) -> None:
    from agent.memory.recall_policy import RecallPolicy

    mind = _fake_mind()
    closed = asyncio.Event()

    async def stalled(scopes):
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(recall_inputs, "recall_timeout_seconds", lambda **kwargs: 1.0)
    monkeypatch.setattr("agent.memory.recall_routing.route_recall", AsyncMock(return_value=(RecallPolicy(), "")))
    monkeypatch.setattr(recall_inputs, "recall_cross_channel", AsyncMock(return_value=[]))
    monkeypatch.setattr(recall_inputs, "match_skills", AsyncMock(return_value=[{"content": "技能"}]))
    mind.recollection.retriever.load_relation_snippets = stalled
    mind.recollection.retriever.recall_split = AsyncMock(return_value=([], [{"content": "事实"}]))
    result = await asyncio.wait_for(mind.recollection.collect([], None, scope="", adapter="", lean=False), 3)
    assert closed.is_set() and result.relations == []
    assert result.memories == [{"content": "事实"}] and result.skills == [{"content": "技能"}]


@pytest.mark.parametrize("fail", [False, True])
async def test_context_exit_drains_sibling_reads(monkeypatch, fail) -> None:
    mind = _fake_mind()
    started, closed = set(), set()
    ready, trigger = asyncio.Event(), asyncio.Event()

    async def wait(name):
        started.add(name)
        if len(started) == 4:
            ready.set()
        try:
            if name == "relations" and fail:
                await trigger.wait()
                raise RuntimeError("relations unavailable")
            await asyncio.Event().wait()
        finally:
            closed.add(name)

    async def recall(*args, plan_ready, **kwargs):
        plan_ready.set_result(["共享查询"])
        return await wait("memory")

    mind.recollection.embedder = SN(embed_query=lambda query: wait("embed"))
    mind.recollection.retriever.recall_split = recall
    mind.recollection.retriever.load_relation_snippets = lambda *args: wait("relations")
    monkeypatch.setattr(recall_inputs, "extract_related_scopes", lambda *args: [])
    monkeypatch.setattr(recall_inputs, "recall_cross_channel", AsyncMock(return_value=[]))
    monkeypatch.setattr(recall_inputs, "match_skills", lambda *args, **kwargs: wait("skills"))
    mind.recollection.memory_store = SN(can_search_vectors=True)
    monkeypatch.setattr("agent.memory.self_profile.load_self_profile", AsyncMock(return_value=None))
    monkeypatch.setattr("agent.memory.self_profile.render_self_profile_block", lambda _, focus: "")
    monkeypatch.setattr("agent.memory.reflection_lifecycle.load_confirmed_block", AsyncMock(return_value=""))
    monkeypatch.setattr("agent.memory.reflection_lifecycle.load_verification_block", AsyncMock(return_value=""))
    task = asyncio.create_task(mind.recollection.collect(
        [{"role": "user", "content": "请查找之前讨论的完整方案"}], None,
        scope="user_qq:1", adapter="qq", lean=False,
    ))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        if fail:
            trigger.set()
            with pytest.raises(ExceptionGroup, match="TaskGroup"):
                await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert closed == started == {"embed", "memory", "relations", "skills"}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
