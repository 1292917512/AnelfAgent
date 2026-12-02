"""任务产出落库治理与反思焦点注入（agent.task.executor）单元测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.memory.memory_types import MemoryType
from agent.task.executor import TaskExecutor
from agent.task.model import TaskDefinition, TaskResult


@pytest.fixture(autouse=True)
def _isolate_recollection(monkeypatch):
    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", AsyncMock(return_value=[]))


@pytest.mark.parametrize("trigger, expected", [("heartbeat", "heartbeat"), ("scheduled", "scheduled"),
                                               ("idle", "idle"), ("manual", "manual"), ("event", "after_reply")])
async def test_task_activity_preserves_trigger_without_changing_prompt(trigger, expected):
    from core.activity import current_activity_owner

    mind = _mind_with_store(_store())
    owners = []

    async def reflect(*args, **kwargs):
        owners.append(current_activity_owner.get())
        return "done"

    mind.reflect.side_effect = reflect
    task = TaskDefinition(name="inspect", prompt="inspect", trigger_event="after_reply")
    await TaskExecutor(mind, mind)._execute_llm(task, None, 0.5, trigger=trigger)
    assert owners[0]["trigger"] == expected
    assert owners[0]["kind"] == "task"
    assert owners[0]["owner_id"] == "inspect"
    assert current_activity_owner.get() is None


@pytest.mark.parametrize("permission", [None, True, False])
async def test_task_output_permission_reaches_reflect_without_auto_routing(permission):
    from services.task import _normalize_task
    from web.routers.config import TaskCreate

    values = {"name": "self_check", "prompt": "检查当前情况"}
    if permission is not None:
        values["allow_output_tools"] = permission
    request = TaskCreate(**values)
    task = TaskDefinition.from_dict(_normalize_task(request.model_dump()))
    mind = _mind_with_store(_store())
    await TaskExecutor(mind, mind)._execute_llm(task, None, 0.5)
    call = mind.reflect.await_args
    assert call.kwargs["allow_output_tools"] is (permission is not False)
    assert call.kwargs["require_output"] is True
    prompt = call.args[0][-1]["content"]
    assert "以最终正文提交任务总结" in prompt
    assert "心跳日志和 end_reply.reason 不替代最终正文" in prompt
    assert ("普通正文不会投递" in prompt) is (permission is not False)
    if permission is False:
        assert "严禁向任何频道/用户发送消息" in prompt


def _mind_with_store(store: SimpleNamespace, reflect_return: str = "产出") -> SimpleNamespace:
    async def complete(*args, **kwargs):
        if kwargs.get("completion") is not None:
            kwargs["completion"].update(reason="completed", messages=[])
        return reflect_return
    return SimpleNamespace(
        reflect=AsyncMock(side_effect=complete),
        memory_store=store,
        embedder=None,
    )


async def test_same_task_revision_reuses_prefix_and_refreshes_run_material(monkeypatch):
    base = [{"role": "system", "content": "固定人设", "_layer": "stable"},
            {"role": "system", "content": "本轮召回材料", "_layer": "memory"}]
    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", AsyncMock(return_value=base))
    monkeypatch.setattr("agent.task.executor.time", SimpleNamespace(strftime=Mock(side_effect=["08:00", "09:00"])))
    monkeypatch.setattr("agent.task.handoff.load_handoff", Mock(side_effect=["前次记录 A", "前次记录 B"]))
    task = TaskDefinition(name="巡检", prompt="核对工作区", handoff=True, allow_output_tools=False,
                          expires_at="2099-01-01", tool_tags=["files"])
    mind = _mind_with_store(_store())
    executor = TaskExecutor(mind, mind)
    prefixes = []
    for clock, prior, note in [("08:00", "A", "人工补充"), ("09:00", "B", "[反思触发原因]\n检查变更")]:
        await executor._execute_llm(task, None, 0.5, extra_note=note)
        messages, = mind.reflect.await_args.args
        assert messages[:-1] == base and messages[-1]["role"] == "user"
        prefix, tail = messages[-1]["content"].split("[执行时间]")
        assert task.prompt in prefix and task.expires_at in prefix
        assert "# HANDOFF" in prefix and "严禁向任何频道/用户发送消息" in prefix
        assert clock in tail and f"[上次交接]\n前次记录 {prior}" in tail and note in tail
        assert mind.reflect.await_args.kwargs["tool_tags"] == ["files"]
        assert mind.reflect.await_args.kwargs["allow_output_tools"] is False
        prefixes.append(prefix)
    assert prefixes[0] == prefixes[1]


def _store(**overrides) -> SimpleNamespace:
    base = dict(
        has_duplicate_content=AsyncMock(return_value=False),
        add=AsyncMock(return_value=1),
        merge_memories=AsyncMock(return_value=9),
        get=AsyncMock(return_value=None),
        update=AsyncMock(return_value=True),
        get_tool_error_stats=AsyncMock(return_value=[]),
        list_recent=AsyncMock(return_value=[]),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestStoreResultDedup:
    async def test_rule_dedup_skips_write(self, monkeypatch) -> None:
        store = _store(has_duplicate_content=AsyncMock(return_value=True))
        mind = _mind_with_store(store)
        result = TaskResult(task_name="t", content="重复内容", memory_type=MemoryType.EPISODIC, source="t")

        await TaskExecutor(mind, mind)._store_result(result)

        store.add.assert_not_awaited()

    async def test_llm_skip_verdict_skips_write(self, monkeypatch) -> None:
        import agent.memory.dedup as dedup

        monkeypatch.setattr(dedup, "gather_dedup_candidates", AsyncMock(return_value=[SimpleNamespace(id=5)]))
        monkeypatch.setattr(dedup, "judge_write", AsyncMock(return_value={"action": "skip"}))
        store = _store()
        mind = _mind_with_store(store)
        result = TaskResult(task_name="t", content="已有等价记忆", memory_type=MemoryType.EPISODIC, source="t")

        await TaskExecutor(mind, mind)._store_result(result)

        store.add.assert_not_awaited()
        store.update.assert_not_awaited()

    async def test_store_verdict_writes_entry(self, monkeypatch) -> None:
        import agent.memory.dedup as dedup

        monkeypatch.setattr(dedup, "gather_dedup_candidates", AsyncMock(return_value=[]))
        monkeypatch.setattr(dedup, "judge_write", AsyncMock(return_value={"action": "store"}))
        store = _store()
        mind = _mind_with_store(store)
        result = TaskResult(task_name="t", content="全新结论", memory_type=MemoryType.EPISODIC, source="t", importance=0.8)

        await TaskExecutor(mind, mind)._store_result(result)

        store.add.assert_awaited_once()
        entry = store.add.await_args.args[0]
        assert entry.content == "全新结论"
        assert entry.importance == 0.8


class TestReflectionFocus:
    async def test_focus_lines_injected_into_prompt(self, monkeypatch) -> None:
        import agent.planning.situation as situation

        store = _store(
            get_tool_error_stats=AsyncMock(return_value=[
                {"tool_name": "web_fetch", "total": 7, "unresolved": 5},
            ]),
            list_recent=AsyncMock(return_value=[
                SimpleNamespace(id=42, content="上次反思：回复偏冗长"),
            ]),
        )
        monkeypatch.setattr(
            situation, "stale_goal_line",
            AsyncMock(return_value="[目标停滞] 1 个活跃目标 ≥7 天未更新: g1(9天)"),
        )
        mind = _mind_with_store(store)
        executor = TaskExecutor(mind, mind)
        task = TaskDefinition(
            name="self_reflection", prompt="p",
            save_result_to_memory=False, tags=["type:reflection"],
        )

        await executor.run(task, trigger="idle")

        prompt_msg = mind.reflect.await_args.args[0][-1]["content"]
        assert "[反思焦点]" in prompt_msg
        assert "web_fetch×7" in prompt_msg
        assert "目标停滞" in prompt_msg
        assert "上次反思 #42" in prompt_msg

    async def test_no_focus_when_all_sources_empty(self, monkeypatch) -> None:
        import agent.planning.situation as situation

        monkeypatch.setattr(situation, "stale_goal_line", AsyncMock(return_value=""))
        store = _store()
        mind = _mind_with_store(store)
        executor = TaskExecutor(mind, mind)
        task = TaskDefinition(
            name="self_reflection", prompt="p",
            save_result_to_memory=False, tags=["type:reflection"],
        )

        await executor.run(task, trigger="idle")

        prompt_msg = mind.reflect.await_args.args[0][-1]["content"]
        assert "[反思焦点]" not in prompt_msg

    async def test_focus_failure_does_not_break_run(self, monkeypatch) -> None:
        import agent.planning.situation as situation

        monkeypatch.setattr(
            situation, "stale_goal_line",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        store = _store(get_tool_error_stats=AsyncMock(side_effect=RuntimeError("boom")))
        mind = _mind_with_store(store)
        executor = TaskExecutor(mind, mind)
        task = TaskDefinition(
            name="self_reflection", prompt="p",
            save_result_to_memory=False, tags=["type:reflection"],
        )

        result = await executor.run(task, trigger="idle")
        assert result is not None

    async def test_non_reflection_task_skips_focus(self) -> None:
        store = _store()
        mind = _mind_with_store(store)
        executor = TaskExecutor(mind, mind)
        task = TaskDefinition(name="plain_task", prompt="p", save_result_to_memory=False)

        await executor.run(task, trigger="manual")

        store.get_tool_error_stats.assert_not_awaited()
