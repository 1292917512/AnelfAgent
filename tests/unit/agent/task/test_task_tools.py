"""任务自管理工具与目标注入单元测试。"""

from __future__ import annotations

import json

import pytest

import agent.task.tools as task_tools
from agent.memory.memory_store import MemoryStore
from agent.planning import tools as planning_tools
from tests.helpers.planning import update_goal


@pytest.fixture
async def store(tmp_path):
    from agent.planning.tracker import planning_store_port

    s = MemoryStore(str(tmp_path / "memory.sqlite3"))
    planning_store_port.set(s)
    yield s
    await s.close()
    # 解除端口施绑，避免后续测试复用到已关闭的 store
    planning_store_port.unbind()


# ==================================================================
# 任务定义 CRUD
# ==================================================================


@pytest.mark.asyncio
async def test_create_task_writes_definition(tmp_path) -> None:
    raw = await task_tools.create_task(
        "daily_brief", "每天早上汇总昨日要点", display_name="每日简报",
        tags="type:reflection,topic:日报",
    )
    data = json.loads(raw)
    assert data["ok"] is True

    path = task_tools._task_path("daily_brief")
    assert path.exists()
    saved = json.loads(path.read_text("utf-8"))
    assert saved["display_name"] == "每日简报"
    assert saved["tags"] == ["type:reflection", "topic:日报"]
    assert saved["tool_tags"] == ["heartbeat"]
    assert saved["allow_output_tools"] is True
    # 创建时记录创建/更新时间戳
    assert saved["created_at"] > 0
    assert saved["updated_at"] == saved["created_at"]

    # 重名拒绝
    raw = await task_tools.create_task("daily_brief", "重复")
    assert "error" in json.loads(raw)
    # 非法命名拒绝
    raw = await task_tools.create_task("Bad Name!", "x")
    assert "error" in json.loads(raw)


@pytest.mark.asyncio
async def test_update_task_partial() -> None:
    await task_tools.create_task("t1", "原始 prompt")
    raw = await task_tools.update_task("t1", prompt="新 prompt", enabled="false")
    data = json.loads(raw)
    assert data["ok"] is True
    assert set(data["changed"]) == {"prompt", "enabled"}

    saved = json.loads(task_tools._task_path("t1").read_text("utf-8"))
    assert saved["prompt"] == "新 prompt"
    assert saved["enabled"] is False
    # 任何字段变更都会刷新 updated_at
    assert saved["updated_at"] >= saved["created_at"]

    # 无字段更新 → 参数错误；不存在 → NOT_FOUND
    assert "error" in json.loads(await task_tools.update_task("t1"))
    assert "error" in json.loads(await task_tools.update_task("nope", prompt="x"))


@pytest.mark.asyncio
async def test_set_task_schedule_modes() -> None:
    await task_tools.create_task("t2", "做点事")

    raw = await task_tools.set_task_schedule("t2", "heartbeat", every_n_beats=6)
    assert json.loads(raw)["ok"] is True

    from agent.heartbeat.config import get_heartbeat_config
    cfg = get_heartbeat_config()
    sched = cfg.get_schedule("t2")
    assert sched is not None
    assert sched.mode.value == "heartbeat"
    assert sched.every_n_beats == 6

    raw = await task_tools.set_task_schedule("t2", "scheduled", schedule_times="09:00,21:30")
    assert json.loads(raw)["ok"] is True
    cfg = get_heartbeat_config()
    assert cfg.get_schedule("t2").schedule_times == ["09:00", "21:30"]

    # scheduled 缺时间 → 参数错误
    assert "error" in json.loads(await task_tools.set_task_schedule("t2", "scheduled"))
    # 不存在任务 → NOT_FOUND
    assert "error" in json.loads(await task_tools.set_task_schedule("ghost", "manual"))

    # manual → 移除调度
    raw = await task_tools.set_task_schedule("t2", "manual")
    assert json.loads(raw)["ok"] is True
    cfg = get_heartbeat_config()
    assert cfg.get_schedule("t2") is None


@pytest.mark.asyncio
async def test_delete_task_removes_schedule() -> None:
    await task_tools.create_task("t3", "做点事")
    await task_tools.set_task_schedule("t3", "heartbeat", every_n_beats=3)

    raw = await task_tools.delete_task("t3")
    data = json.loads(raw)
    assert data["ok"] is True
    assert data["schedule_removed"] is True
    assert not task_tools._task_path("t3").exists()

    from agent.heartbeat.config import get_heartbeat_config
    assert get_heartbeat_config().get_schedule("t3") is None


@pytest.mark.asyncio
async def test_set_task_schedule_idle_single_instance() -> None:
    await task_tools.create_task("self_reflection", "空闲思考 A")
    await task_tools.create_task("ib", "空闲思考 B")

    # 首条 idle 调度允许
    raw = await task_tools.set_task_schedule("self_reflection", "idle", every_n_beats=4)
    assert json.loads(raw)["ok"] is True

    from agent.heartbeat.config import ScheduleMode, get_heartbeat_config
    cfg = get_heartbeat_config()
    sched = cfg.get_schedule("self_reflection")
    assert sched.mode == ScheduleMode.IDLE
    assert sched.every_n_beats == 4

    # 第二条 idle 调度拒绝（思考刷新计数，多条互相抢占）
    raw = await task_tools.set_task_schedule("ib", "idle", every_n_beats=3)
    data = json.loads(raw)
    assert "error" in data and "仅允许一条" in data["error"]
    assert cfg.get_schedule("ib") is None

    # 同一任务重设 idle（upsert 自身）不触发单例冲突
    raw = await task_tools.set_task_schedule("self_reflection", "idle", every_n_beats=6)
    assert json.loads(raw)["ok"] is True
    assert get_heartbeat_config().get_schedule("self_reflection").every_n_beats == 6

    # 切回 manual 后，其他任务可再设 idle
    await task_tools.set_task_schedule("self_reflection", "manual")
    raw = await task_tools.set_task_schedule("ib", "idle", every_n_beats=4)
    assert json.loads(raw)["ok"] is True
    for mode in ("heartbeat", "scheduled"):
        raw = await task_tools.set_task_schedule("self_reflection", mode, schedule_times="09:00")
        assert "error" in json.loads(raw)


# ==================================================================
# 目标态势（agent.planning.situation）
# ==================================================================


@pytest.mark.asyncio
async def test_goals_situation_render(store) -> None:
    raw = await planning_tools.create_goal("整理周报", steps="收集|汇总|发送")
    goal = json.loads(raw)["goal"]

    from agent.planning import situation
    situation.reset()
    await situation.ensure_snapshot()
    content = situation.render("user_qq:1")
    assert "[规划态势]" in content
    assert goal["goal_id"] in content
    assert "0/3 步" in content
    assert "○收集" in content

    # 完成态目标不再注入
    result = json.loads(await update_goal(goal["goal_id"], goal_status="completed"))
    assert result["success"] is True
    await situation.ensure_snapshot()
    assert situation.render("user_qq:1") == ""
    situation.reset()


@pytest.mark.asyncio
async def test_goal_entries_scope_isolation(store) -> None:
    """present_plan 产出的对话内计划按 scope 隔离，长期目标全局可见。"""
    from agent.planning import situation, tracker

    await tracker.submit_plan("user_qq:1", "会话内计划", tracker.parse_steps("步骤一"))
    await planning_tools.create_goal("长期目标")

    situation.reset()
    await situation.ensure_snapshot()
    own = situation.render("user_qq:1")
    assert "会话内计划" in own
    assert "长期目标" in own

    other = situation.render("user_qq:2")
    assert "会话内计划" not in other
    assert "长期目标" in other
    situation.reset()


@pytest.mark.asyncio
async def test_goal_tags_linkage(store) -> None:
    """goal:{id} 标签：创建时打上，get_goal 可反查关联记忆。"""
    raw = await planning_tools.create_goal("有关联的目标")
    goal = json.loads(raw)["goal"]

    from agent.memory.memory_types import MemoryEntry, MemoryType
    await store.add(MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content="与该目标相关的事实",
        tags=[f"goal:{goal['goal_id']}", "type:fact"],
    ))

    raw = await planning_tools.get_goal(goal["goal_id"])
    data = json.loads(raw)
    assert data["success"] is True
    assert data["related_memory_count"] == 1


# ==================================================================
# 任务定义可选覆盖字段（model_id / reasoning_effort / handoff / 布尔开关）
# ==================================================================


class TestTaskOptionalOverrides:
    async def test_create_with_overrides(self) -> None:
        raw = await task_tools.create_task(
            "cheap_routine", "例行整理",
            model_id="glm-flash", reasoning_effort="low",
            handoff=True, null_keywords="暂无,无需处理",
        )
        assert json.loads(raw)["ok"] is True
        saved = json.loads(task_tools._task_path("cheap_routine").read_text("utf-8"))
        assert saved["model_id"] == "glm-flash"
        assert saved["reasoning_effort"] == "low"
        assert saved["handoff"] is True
        assert saved["null_keywords"] == ["暂无", "无需处理"]

    async def test_create_rejects_invalid_effort(self) -> None:
        raw = await task_tools.create_task("bad_effort", "x", reasoning_effort="ultra")
        assert "error" in json.loads(raw)

    async def test_update_overrides_set_and_clear(self) -> None:
        await task_tools.create_task("ov_task", "做点事", model_id="m1", reasoning_effort="high")

        raw = await task_tools.update_task(
            "ov_task", model_id="m2", reasoning_effort="low",
            handoff="true", allow_output_tools="true",
            save_result_to_memory="false", null_keywords="无产出",
        )
        data = json.loads(raw)
        assert data["ok"] is True
        assert set(data["changed"]) == {
            "model_id", "reasoning_effort", "handoff",
            "allow_output_tools", "save_result_to_memory", "null_keywords",
        }
        saved = json.loads(task_tools._task_path("ov_task").read_text("utf-8"))
        assert saved["model_id"] == "m2"
        assert saved["reasoning_effort"] == "low"
        assert saved["handoff"] is True
        assert saved["allow_output_tools"] is True
        assert saved["save_result_to_memory"] is False
        assert saved["null_keywords"] == ["无产出"]

        # clear 恢复默认（字段移除），布尔开关可回拨
        raw = await task_tools.update_task(
            "ov_task", model_id="clear", reasoning_effort="none",
            handoff="false", allow_output_tools="false",
        )
        assert json.loads(raw)["ok"] is True
        saved = json.loads(task_tools._task_path("ov_task").read_text("utf-8"))
        assert "model_id" not in saved
        assert "reasoning_effort" not in saved
        assert saved["handoff"] is False
        assert saved["allow_output_tools"] is False

    async def test_update_rejects_invalid_effort_keeps_file(self) -> None:
        await task_tools.create_task("keep_me", "做点事")
        before = task_tools._task_path("keep_me").read_text("utf-8")
        raw = await task_tools.update_task("keep_me", reasoning_effort="turbo")
        assert "error" in json.loads(raw)
        assert task_tools._task_path("keep_me").read_text("utf-8") == before


async def test_web_folder_and_ai_share_one_task_identity(monkeypatch) -> None:
    from agent.task.registry import TaskRegistry
    from services.task import TaskService, TaskServiceError

    service = TaskService()
    monkeypatch.setattr(service, "reload_registry", lambda: None)
    payload = {"name": "daily_report", "folder": "reports/daily", "prompt": "旧任务"}
    await service.create_task(payload)
    assert TaskRegistry().get("daily_report").folder == "reports/daily"
    assert json.loads(await task_tools.update_task("daily_report", prompt="新任务"))["ok"]
    assert service.get_task("daily_report", "reports/daily")["prompt"] == "新任务"
    assert json.loads(await task_tools.set_task_schedule("daily_report", "heartbeat", every_n_beats=3))["ok"]
    assert "error" in json.loads(await task_tools.create_task("daily_report", "重复"))
    with pytest.raises(TaskServiceError) as exc:
        await service.create_task({**payload, "folder": "other"})
    assert exc.value.status_code == 409
    assert json.loads(await task_tools.delete_task("daily_report"))["ok"]
    assert not TaskRegistry().list_all()


async def test_duplicate_definitions_do_not_silently_replace_or_delete_each_other() -> None:
    root = task_tools._tasks_dir()
    for folder in ("first", "second"):
        path = root / folder / "same.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"name": "same", "prompt": folder}), encoding="utf-8")
    from agent.task.registry import TaskRegistry
    registry = TaskRegistry()
    assert registry.get("same") is None and registry.task_file_exists("same")
    assert "error" in json.loads(await task_tools.delete_task("same"))
    assert len(list(root.rglob("same.json"))) == 2
