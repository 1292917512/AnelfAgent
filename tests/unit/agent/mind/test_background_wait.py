"""后台任务注册表与等待意图挂起（think_loop）单元测试。

覆盖：
- BackgroundTaskRegistry：登记/完成/快照/等待/去重/轮内轮外路由
- think_loop 挂起点：等待意图 → 挂起会合，完成注入 / 超时降级 / 预算耗尽后保持静默
- REFLECT 模式：连续纯文本上限 + 输出纪律提示注入
- DelegationManager：后台委托登记注册表、完成后的轮外通知（完成即新 turn）
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.think_loop_fakes import (
    FakeMind,
    FakeModelInvoker,
    end_reply_result,
    run_think_loop,
    text_result,
    tool_result,
)

from agent.mind.background.tasks import BackgroundTaskRegistry
from agent.mind.execution.state import ThinkMode


async def test_cancel_scope_keeps_results_without_waking_cancelled_conversation():
    registry = BackgroundTaskRegistry()
    wake = AsyncMock()
    registry.set_unclaimed_callback(wake)
    started = asyncio.Event()

    async def operation():
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    task_id = registry.submit("web", "vision", "image", operation)
    other = registry.register("other", "shell", "unrelated")
    await started.wait()
    try:
        result = await registry.cancel_scope("web")
        assert result[0]["terminated"]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not registry.running("web")
        assert registry.completed("web")[0].task_id == task_id
        assert registry.completed("web")[0].success is False
        wake.assert_not_called()
        assert registry.running("other")[0].task_id == other
    finally:
        await registry.close()


async def test_waiter_keeps_entire_burst_until_claimed(monkeypatch):
    from agent.mind.background import tasks

    registry = BackgroundTaskRegistry()
    notices = []
    registry.set_unclaimed_callback(lambda *args: notices.append(args))
    ids = [registry.register("room", "shell", "probe") for _ in range(32)]
    waiter = asyncio.create_task(registry.wait_any("room", 2))
    await asyncio.sleep(0)
    for key in ids:
        registry.complete(key, True, "ok", claimed=False)
    registry.register("room", "shell", "next")
    assert [fact.task_id for fact in (await waiter).completions] == ids
    assert not notices

    monkeypatch.setattr(tasks, "_MAX_HISTORY", 4)
    registry.register("other", "shell", "next")
    assert len(registry.completed("room")) == 4
    assert len(registry.running("room")) == 1
    await registry.close()


async def test_slow_and_failed_notification_cannot_evict_unclaimed_result(monkeypatch):
    from agent.mind.background import tasks

    registry = BackgroundTaskRegistry()
    release = asyncio.Event()

    async def fail(*args):
        await release.wait()
        raise OSError("unavailable")

    monkeypatch.setattr(tasks, "_MAX_HISTORY", 1)
    registry.set_unclaimed_callback(fail)
    ids = [registry.register("room", "probe", "child") for _ in range(3)]
    for key in ids:
        registry.complete(key, True, "ready")
    registry.register("room", "probe", "next")
    assert len(registry.completed("room")) == 3
    release.set()
    errors = await asyncio.gather(*registry._tasks, return_exceptions=True)
    assert len(errors) == 3 and all(isinstance(error, OSError) for error in errors)
    registry.register("room", "probe", "later")
    assert [r.task_id for r in (await registry.wait_any("room", 0)).completions] == ids
    await registry.close()


async def test_close_before_first_notice_tick_reaps_both_callbacks():
    registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
    notice = AsyncMock()
    registry.set_unclaimed_callback(notice)
    registry.set_alert_callback(notice)
    tid = registry.register("room", "probe", "pending")
    registry.alert_timeout(tid, "check progress")
    registry.complete(tid, True, "done")
    await registry.close()
    assert not registry._tasks and notice.call_count == 2


async def test_background_events_use_owner_loop_in_embedded_host(monkeypatch):
    from agent.mind.background import tasks
    from core.cancellation import ExecutionSignal, execution_signal

    emitted = []

    async def emit(event, payload):
        emitted.append(payload["status"])

    async def host():
        registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
        with execution_signal(ExecutionSignal("room", "turn")):
            key = registry.register("room", "probe", "child")
            await asyncio.to_thread(registry.complete, key, True, "ready")
            await asyncio.sleep(0)
            assert [r.task_id for r in registry.completed("room")] == [key]
        await registry.close()

    monkeypatch.setattr(tasks.event_bus, "emit", emit)
    await asyncio.to_thread(lambda: asyncio.run(host()))
    assert emitted == ["running", "done"]


async def test_threaded_registration_and_shutdown_keep_channel_records_consistent():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
    begin = threading.Event()
    scopes = ["user_qq:same", "user_telegram:same", "group_feishu:same#thread", "user_webui:same#window"]

    def register(scope):
        begin.wait(2)
        accepted = []
        for _ in range(20):
            try:
                accepted.append(registry.register(scope, "shell", "isolated work"))
            except RuntimeError:
                break
        return scope, accepted

    with ThreadPoolExecutor(max_workers=4) as pool:
        work = [pool.submit(register, scope) for scope in scopes]
        begin.set()
        for _ in range(4):
            for scope in scopes:
                registry.snapshot(scope)
            await asyncio.sleep(0)
        await registry.close()
        for future in work:
            scope, accepted = future.result(timeout=3)
            assert {task.task_id for task in registry.running(scope)} == set(accepted)
            with pytest.raises(RuntimeError, match="关闭"):
                registry.register(scope, "shell", "late work")


@pytest.fixture(autouse=True)
def deliver_mock(monkeypatch):
    """监测发送管道，验证执行过程不会自行对外投递。"""
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr("agent.channel.output_tools.execute_send_action", mock)
    return mock


# ==================================================================
# BackgroundTaskRegistry 单元测试
# ==================================================================

class TestBackgroundTaskRegistry:
    async def test_directed_wait_ignores_other_alerts_and_previews_only_new_bytes(self, tmp_path) -> None:
        import json

        from agent.mind.interrupt import InterruptRegistry
        from agent.mind.tools import background
        from core.conversation_scope import bind_scope, reset_scope

        scope = "user_webui:1"
        registry = BackgroundTaskRegistry()
        background.mind_port.set(SimpleNamespace(pfc=SimpleNamespace(message_revision=0),
                                                 background_tasks=registry, interrupts=InterruptRegistry()))
        token = bind_scope(scope)
        task = registry.register(scope, "shell", "build")
        unrelated = registry.register(scope, "shell", "test")
        path = tmp_path / "build.log"
        path.write_text("好" * 340, encoding="utf-8")
        registry.attach_output_file(task, str(path))
        registry.attach_progress(task, lambda: {"phase": "running"})
        try:
            assert await registry.wait_progress("user_webui:2", task) == {}
            waiter = asyncio.create_task(background.wait_background_tasks(task, timeout=3))
            await asyncio.sleep(0)
            registry.alert_timeout(unrelated, "unrelated")
            await asyncio.sleep(0.02)
            assert not waiter.done()
            registry.alert_timeout(task, "target")
            result = json.loads(await asyncio.wait_for(waiter, 1))
            assert result["reason"] == "alert" and result["task_success"] is None
            assert result["phase"] == "running" and result["output_tail"] == "好" * 320
            assert result["output_bytes"] == 1020 and not result["done"]
            repeated = json.loads(await background.wait_background_tasks(task, timeout=0))
            assert repeated["reason"] == "timeout" and "output_tail" not in repeated
            delta = json.loads(await background.check_background_tasks(task))
            assert delta["delta"] == "好" * 340
            with path.open("ab") as stream:
                stream.write("下一步".encode("utf-8"))
            assert (await registry.wait_progress(scope, task))["output_tail"] == "下一步"
            path.unlink()
            missing = json.loads(await background.wait_background_tasks(task, timeout=0))
            assert missing["reason"] == "timeout" and "output_bytes" not in missing
        finally:
            reset_scope(token)
            background.mind_port.unbind()
            await registry.close()

    async def test_explicit_wait_yields_to_new_cross_channel_message_without_cancelling(self, monkeypatch) -> None:
        import json

        from agent.messages.presets import MessageUser
        from agent.mind.interrupt import InterruptRegistry
        from agent.mind.prefrontal_cortex import PrefrontalCortex
        from agent.mind.tools import background
        from core.conversation_scope import bind_scope, reset_scope

        entity = SimpleNamespace(add_conversations_num=lambda: 0, personality={}, uid=0)
        registry = BackgroundTaskRegistry()
        pfc = PrefrontalCortex(everything_data=SimpleNamespace(get_anything=AsyncMock(return_value=entity)),
                               on_direct_input=registry.wake_input_waiters)
        background.mind_port.set(SimpleNamespace(pfc=pfc, background_tasks=registry, interrupts=InterruptRegistry()))
        monkeypatch.setattr("agent.mind.background.tasks._POLL_INTERVAL", 60)
        task_id = registry.register("user_webui:1", "vision", "read image")
        token = bind_scope("user_webui:1")
        try:
            waiter = asyncio.create_task(background.wait_background_tasks(task_id, timeout=5))
            await asyncio.sleep(0)
            await pfc.add_task(MessageUser(uid="2", adapter_key="qq", text_content="another request"))
            result = json.loads(await asyncio.wait_for(waiter, 1))
            assert result["reason"] == "interrupted" and result["task_id"] == task_id
            assert not result["done"] and result["task_success"] is None
            assert registry.running("user_webui:1")[0].task_id == task_id
            assert not registry._waiters and not registry._wait_targets
            registry.complete(task_id, False, "backend failed")
            ended = json.loads(await background.wait_background_tasks(task_id))
            assert ended["done"] and ended["task_success"] is False and ended["reason"] == "completed"
            assert pfc.peek_all_tasks()[0][0] == "user_qq:2"
        finally:
            reset_scope(token)
            background.mind_port.unbind()
            await registry.close()

    async def test_new_input_only_wakes_interruptible_waiters_and_keeps_workflow_claim(self) -> None:
        registry = BackgroundTaskRegistry()
        task_id = registry.register("_global", "vision", "A")
        workflow = asyncio.create_task(registry.wait_for_results("_global", [task_id]))
        chat = asyncio.create_task(registry.wait_any("_global", 30, AsyncMock(return_value=True), task_id=task_id))
        try:
            await asyncio.sleep(0)
            registry.wake_input_waiters()
            assert (await asyncio.wait_for(chat, 1)).reason == "interrupted"
            assert not workflow.done()
            registry.complete(task_id, True, "ready")
            result, = await asyncio.wait_for(workflow, 1)
            assert result.summary == "ready" and not registry._waiters and not registry._wait_targets
        finally:
            for pending in (chat, workflow):
                pending.cancel()
            await asyncio.gather(chat, workflow, return_exceptions=True)
            await registry.close()

    async def test_selected_wait_does_not_claim_other_tasks(self) -> None:
        registry = BackgroundTaskRegistry()
        notices = []
        registry.set_unclaimed_callback(lambda *args: notices.append(args))
        a = registry.register("user_qq:1", "vision", "A")
        b = registry.register("user_qq:1", "shell", "B")
        waiter = asyncio.create_task(registry.wait_any("user_qq:1", 2, task_id=a))
        await asyncio.sleep(0)
        assert not registry.complete(b, True, "B done")
        assert registry.complete(a, True, "A done")
        result = await waiter
        assert [item.task_id for item in result.completions] == [a]
        assert len(notices) == 1 and notices[0][1] == "B"
        with pytest.raises(ValueError):
            await registry.wait_any("user_qq:2", 0, task_id=a)

    async def test_interrupted_wait_routes_racing_completion_once(self) -> None:
        registry = BackgroundTaskRegistry()
        notices = []
        registry.set_unclaimed_callback(lambda *args: notices.append(args))
        task_id = registry.register("user_qq:1", "vision", "A")
        waiter = asyncio.create_task(registry.wait_any("user_qq:1", 2, AsyncMock(return_value=True)))
        await asyncio.sleep(0)
        registry.complete(task_id, True, "done")
        assert (await waiter).reason == "interrupted"
        assert len(notices) == 1 and task_id in notices[0][2]
        assert not (await registry.wait_any("user_qq:1", 0)).completions

    async def test_submitted_task_cancel_and_shutdown_reach_terminal_state(self) -> None:
        registry = BackgroundTaskRegistry()
        async def operation() -> str:
            await asyncio.sleep(10)
            return "done"
        task_id = registry.submit("user_qq:1", "vision", "image", operation)
        assert registry.terminate("user_qq:2", task_id)["ok"] is False
        assert registry.terminate("user_qq:1", task_id)["terminated"] is True
        await registry.close()
        assert registry.running("user_qq:1") == []
        assert registry.completed("user_qq:1")[0].success is False

    async def test_late_completion_and_alert_do_not_wake_after_shutdown(self) -> None:
        registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
        callback = AsyncMock()
        registry.set_unclaimed_callback(callback)
        registry.set_alert_callback(callback)
        task_id = registry.register("user_qq:1", "shell", "关闭中的操作")
        await registry.close()
        await asyncio.to_thread(registry.alert_timeout, task_id, "迟到提醒")
        await asyncio.to_thread(registry.complete, task_id, True, "迟到完成")
        await asyncio.sleep(0)
        callback.assert_not_called()
        assert registry.completed("user_qq:1")[0].success is True

    def test_internal_maintenance_is_observable_without_joining_reply(self) -> None:
        registry = BackgroundTaskRegistry()
        registry.register("user_qq:1", "llm_hook", "review", joinable=False)
        task = registry.register("user_qq:1", "delegation", "requested work")
        assert len(registry.running("user_qq:1")) == 2
        assert [item.task_id for item in registry.running("user_qq:1", joinable_only=True)] == [task]

    def test_register_and_running(self) -> None:
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "生成图片")
        running = registry.running("user_1")
        assert [t.task_id for t in running] == [task_id]
        assert running[0].description == "生成图片"
        # scope 隔离
        assert registry.running("user_2") == []

    def test_complete_marks_done(self) -> None:
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "生成图片")
        claimed = registry.complete(task_id, True, "图片已生成")
        assert not claimed  # 无等待者 → 轮外通知路径
        assert registry.running("user_1") == []
        completed = registry.completed("user_1")
        assert len(completed) == 1
        assert completed[0].success and completed[0].summary == "图片已生成"

    def test_complete_idempotent(self) -> None:
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "任务")
        registry.complete(task_id, True, "done")
        # 重复 complete 不报错、状态不翻转
        assert registry.complete(task_id, False, "x") is True
        assert registry.completed("user_1")[0].success is True

    async def test_wait_any_completed(self) -> None:
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "任务")

        async def finisher() -> None:
            await asyncio.sleep(0.05)
            registry.complete(task_id, True, "结果")

        asyncio.create_task(finisher())
        result = await registry.wait_any("user_1", timeout=5)
        assert result.reason == "completed"
        assert [c.task_id for c in result.completions] == [task_id]

    async def test_wait_any_timeout(self) -> None:
        registry = BackgroundTaskRegistry()
        registry.register("user_1", "delegation", "任务")
        t0 = time.monotonic()
        result = await registry.wait_any("user_1", timeout=0.1)
        assert result.reason == "timeout"
        assert time.monotonic() - t0 < 2

    async def test_wait_any_aborted(self) -> None:
        registry = BackgroundTaskRegistry()
        registry.register("user_1", "delegation", "任务")

        async def abort() -> bool:
            return True

        result = await registry.wait_any("user_1", timeout=5, should_abort=abort)
        assert result.reason == "interrupted"
        assert result.completions == []

    async def test_wait_claimed_by_waiter(self) -> None:
        """有等待者时 complete 返回 True（轮内会合），事件不标记已送达前由 wait 消费。"""
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "任务")
        outcomes: List[bool] = []

        async def finisher() -> None:
            await asyncio.sleep(0.05)
            outcomes.append(registry.complete(task_id, True, "结果"))

        asyncio.create_task(finisher())
        result = await registry.wait_any("user_1", timeout=5)
        assert result.reason == "completed"
        assert outcomes == [True]

    async def test_delivered_completions_not_reinjected(self) -> None:
        """已送达的完成事件不会被后续 wait_any 重复返回（消费去重）。"""
        registry = BackgroundTaskRegistry()
        task_id = registry.register("user_1", "delegation", "任务")
        registry.complete(task_id, True, "结果")  # 无等待者 → 已送达（轮外）
        result = await registry.wait_any("user_1", timeout=0.1)
        assert result.reason == "timeout"  # 不会拿到已送达事件

    def test_snapshot(self) -> None:
        registry = BackgroundTaskRegistry()
        running_id = registry.register("user_1", "delegation", "运行中任务")
        done_id = registry.register("user_1", "delegation", "已完成任务")
        registry.complete(done_id, False, "失败原因")
        snapshot = registry.snapshot("user_1")
        assert [t["task_id"] for t in snapshot["running"]] == [running_id]
        assert len(snapshot["completed"]) == 1
        assert snapshot["completed"][0]["success"] is False

    def test_unclaimed_callback_fires_for_all_scopes(self) -> None:
        """轮外完成对非 conversation scope（_global / reflect:*）也触发回调——
        完成事实不因 scope 静默丢弃（兜底去向由回调侧决定）。"""
        registry = BackgroundTaskRegistry()
        calls: List[tuple] = []
        registry.set_unclaimed_callback(
            lambda scope, desc, summary, success: calls.append((scope, desc, summary, success)),
        )
        tid_global = registry.register("_global", "shell", "监控脚本")
        registry.complete(tid_global, False, "执行超时（>1200s），进程已终止")
        tid_reflect = registry.register("reflect:abc", "shell", "心跳任务里的后台命令")
        registry.complete(tid_reflect, True, "退出码 0")
        assert calls == [
            ("_global", "监控脚本", f"[task_id:{tid_global}] 执行超时（>1200s），进程已终止", False),
            ("reflect:abc", "心跳任务里的后台命令", f"[task_id:{tid_reflect}] 退出码 0", True),
        ]

    def test_alert_timeout_reaches_callback_only_when_running(self) -> None:
        """超时提醒只对仍在运行的任务触发，且不改变任务状态（不置 done）。"""
        registry = BackgroundTaskRegistry()
        alerts: List[tuple] = []
        registry.set_alert_callback(
            lambda scope, desc, detail, tid: alerts.append((scope, desc, detail, tid)))
        tid = registry.register("user_1", "shell", "下载任务", expected_seconds=60)
        registry.alert_timeout(tid, "已运行 70s（预期 60s），还在勤勤恳恳地跑")
        assert alerts == [
            ("user_1", "下载任务", "已运行 70s（预期 60s），还在勤勤恳恳地跑", tid),
        ]
        # 任务状态不受提醒影响：仍运行中
        assert [t.task_id for t in registry.running("user_1")] == [tid]
        # 已完成的任务不再提醒
        registry.complete(tid, True, "退出码 0")
        registry.alert_timeout(tid, "迟到的提醒")
        assert len(alerts) == 1

    def test_terminate_routes_and_errors(self) -> None:
        """terminate：跨会话拒绝 / 不存在 / 无句柄 / killer 受理 / 已结束幂等。"""
        registry = BackgroundTaskRegistry()
        # 不存在
        assert registry.terminate("user_1", "nope")["ok"] is False
        # 跨会话
        tid = registry.register("user_1", "shell", "任务")
        assert registry.terminate("user_2", tid)["ok"] is False
        # 无终止句柄
        assert "不支持终止" in registry.terminate("user_1", tid)["error"]
        # killer 受理：只发信号，终态仍由生产者完成路径登记
        registry.attach_killer(tid, lambda: True)
        result = registry.terminate("user_1", tid)
        assert result["ok"] and result["terminated"]
        assert registry.running("user_1")  # 状态未翻转，等待生产者登记终态
        # 已结束幂等返回
        registry.complete(tid, False, "已被 AI 终止")
        result = registry.terminate("user_1", tid)
        assert result["ok"] and result["already_finished"] and not result["terminated"]
        assert result["task_success"] is False and "success" not in result

    def test_snapshot_includes_expected_seconds(self) -> None:
        registry = BackgroundTaskRegistry()
        registry.register("user_1", "shell", "有预期", expected_seconds=120)
        registry.register("user_1", "shell", "无预期")
        running = {t["description"]: t for t in registry.snapshot("user_1")["running"]}
        assert running["有预期"]["expected_seconds"] == 120
        assert running["无预期"]["expected_seconds"] == 0


# ==================================================================
# think_loop 挂起点测试
# ==================================================================

class _WaitModel(FakeModelInvoker):
    async def invoke(self, messages, tools, anything=None, *, tool_choice=None, options=None,
        stream=False, on_delta=None, purpose="reply", iteration=None, cache_tail_anchor=True,
        abort_event=None, on_tool_call_ready=None, tool_view=None):
        self._mind.llm_calls += 1
        if self._mind.llm_calls == 1:
            return text_result(self._mind._wait_text)
        if self._mind._queue:
            return self._mind._queue.pop(0)
        return end_reply_result()



class _WaitMind(FakeMind):
    """Mind 替身：首轮输出等待意图文本，之后按队列返回结果。"""

    def __init__(self, wait_text: str = "子代理的后台任务还在跑喵～") -> None:
        super().__init__(config_overrides={
            "force_tool_use": True,
            "background_wait_timeout": 0.2,
            "background_wait_budget": 0.25,
        })
        self.background_tasks = BackgroundTaskRegistry()
        self.interrupts = None
        self._wait_text = wait_text
        self._queue: List = []
        self.model_invoker = _WaitModel(self)



def _run_reply(mind, anything, steps: Optional[List[str]] = None, chain: Optional[List] = None):
    return run_think_loop(
        mind, anything=anything, steps=steps, chain=chain,
        safety_limit=10, tools=[{"type": "function", "function": {"name": "end_reply"}}],
        base_messages=[{"role": "user", "content": "图片好了吗"}],
    )


class TestWaitSuspension:
    async def test_wait_intent_suspends_and_injects_completion(self, anything) -> None:
        """等待意图 + 后台任务完成 → 挂起会合，结果注入循环，不计独白、不熔断。"""
        mind = _WaitMind()
        # 注册后台任务（scope="_global"，测试无 think_session 绑定）
        task_id = mind.background_tasks.register("_global", "delegation", "生成图片")
        mind._queue = [tool_result("", ["end_reply"], '{"silent": true}')]

        async def finisher() -> None:
            # 等循环真正进入挂起（_wait_targets 登记）再完成任务——
            # 固定时延在并行负载下是竞态（循环首轮耗时不确定）
            for _ in range(400):
                if mind.background_tasks._wait_targets.get("_global"):
                    break
                await asyncio.sleep(0.005)
            mind.background_tasks.complete(task_id, True, "图片已生成: /tmp/a.png")

        chain: List = []
        steps: List[str] = []
        asyncio.create_task(finisher())
        await _run_reply(mind, anything, steps, chain)

        # 第 1 轮等待文本 → 挂起 → 完成注入 → 第 2 轮 end_reply
        assert mind.llm_calls == 2
        assert any("等待后台任务（completed" in s for s in steps)
        injected = [m for m in chain if m.get("role") == "system" and "后台任务完成" in m.get("content", "")]
        assert injected and "图片已生成" in injected[0]["content"]

    async def test_wait_timeout_degrades_to_prompt(self, anything) -> None:
        """挂起超时 → 注入「仍在运行」提示，AI 随后正常结束。"""
        mind = _WaitMind()
        mind.background_tasks.register("_global", "delegation", "生成图片")
        steps: List[str] = []
        chain: List = []
        await _run_reply(mind, anything, steps, chain)

        assert any("等待后台任务（timeout" in s for s in steps)
        injected = [m for m in chain if m.get("role") == "system" and "仍未完成" in m.get("content", "")]
        assert injected

    async def test_wait_timeout_zeroes_budget_without_delivery(self, anything, deliver_mock) -> None:
        """等待预算耗尽后收束正文，无可路由会话时不投递。"""
        mind = _WaitMind()
        mind.background_tasks.register("_global", "delegation", "生成图片")
        mind._queue = [text_result(mind._wait_text) for _ in range(5)]
        steps: List[str] = []
        chain: List = []
        await _run_reply(mind, anything, steps, chain)

        assert any("等待后台任务（timeout" in s for s in steps)
        # 第一次挂起超时，下一轮交回控制权；无路由时跳过投递
        assert not any("delivery_status:skipped" in s for s in steps)
        assert mind.llm_calls == 2
        deliver_mock.assert_not_awaited()
        assert not any(
            "未调用工具" in m.get("content", "")
            for m in chain if m.get("role") == "system"
        )

    async def test_any_text_with_tasks_suspends_once(self, anything) -> None:
        """有后台任务时纯文本先会合一次，超时后不反复调用模型。"""
        mind = _WaitMind(wait_text="我今天心情不太好喵，想随便聊聊")
        mind.background_tasks.register("_global", "delegation", "生成图片")
        mind._queue = [text_result("我还是不太舒服") for _ in range(5)]
        steps: List[str] = []
        chain: List = []
        await _run_reply(mind, anything, steps, chain)

        assert sum("等待后台任务" in s for s in steps) == 1
        # 超时提示含任务查询路径
        hints = [m for m in chain if m.get("role") == "system" and "check_background_tasks" in m.get("content", "")]
        assert hints
        assert not any("delivery_status:skipped" in s for s in steps)

    async def test_no_tasks_text_ends_without_delivery(self, anything, deliver_mock) -> None:
        """无后台任务时直接收束，无路由会话不投递。"""
        mind = _WaitMind()
        mind._queue = [text_result(mind._wait_text) for _ in range(6)]
        steps: List[str] = []
        chain: List = []
        await _run_reply(mind, anything, steps, chain)

        assert mind.llm_calls == 1
        assert not any("delivery_status:skipped" in s for s in steps)
        deliver_mock.assert_not_awaited()
        assert not any(
            "未调用工具" in m.get("content", "")
            for m in chain if m.get("role") == "system"
        )


# ==================================================================
# REFLECT 模式防护测试
# ==================================================================

class TestReflectGuards:
    async def test_reflect_pure_text_stops_at_three(self, anything) -> None:
        """REFLECT 持续输出纯文本：恰好 3 次后结束循环，产出累积在 collected_text。"""
        mind = _WaitMind(wait_text="内心反思草稿")
        mind._queue = [text_result("继续反思") for _ in range(10)]
        collected: List[str] = []
        steps: List[str] = []
        await run_think_loop(
            mind, mode=ThinkMode.REFLECT, steps=steps, collected_text=collected,
            safety_limit=100, tools=[{"type": "function", "function": {"name": "recall"}}],
            base_messages=[{"role": "user", "content": "反思一下"}],
        )
        assert len(collected) == 3
        assert mind.llm_calls == 3
        assert any("反思连续纯文本" in s for s in steps)

    async def test_reflect_discipline_injected_when_unsupported(self, anything) -> None:
        """端点不支持强制 tool_choice 时，REFLECT 同样注入输出纪律提示。"""
        mind = _WaitMind()
        mind.models.llm = SimpleNamespace(config=SimpleNamespace(supports_forced_tool_choice=False))
        seen: List[str] = []
        original = mind.model_invoker.invoke

        async def spy(messages, tools, anything=None, *, tool_choice=None, options=None,
                      stream=False, on_delta=None, purpose="reply", **kwargs):
            seen.append(messages[-1]["content"])
            return await original(
                messages, tools, anything, tool_choice=tool_choice, options=options,
                stream=stream, on_delta=on_delta, purpose=purpose, **kwargs,
            )

        mind.model_invoker.invoke = spy
        await run_think_loop(
            mind, mode=ThinkMode.REFLECT, safety_limit=2,
            tools=[{"type": "function", "function": {"name": "recall"}}],
            base_messages=[{"role": "user", "content": "反思一下"}],
        )
        assert seen
        assert all("输出纪律" in content for content in seen)


# ==================================================================
# DelegationManager 后台委托与注册表集成
# ==================================================================

class _DelegationMind:
    """DelegationManager 集成测试用 Mind 替身。"""

    def __init__(self, output: str = "子任务完成") -> None:
        self.reflect = AsyncMock(return_value=output)
        self.background_tasks = BackgroundTaskRegistry()
        self.driver = SimpleNamespace(request_cycle=MagicMock())
        from agent.mind.prefrontal_cortex import PrefrontalCortex
        self.pfc = PrefrontalCortex(SimpleNamespace())
        self.pfc.get_adapter_key = lambda scope: "test"
        # 镜像 on_task_unclaimed：轮外完成经回调排入回复队列并触发新一轮
        self.background_tasks.set_unclaimed_callback(self.on_task_unclaimed)
        self.model_invoker = SimpleNamespace(get_context_length=lambda: 128000)
        self.models = SimpleNamespace(llm_manager=None)

    def on_task_unclaimed(self, scope: str, description: str, summary: str, success: bool = True):
        # 镜像 on_task_unclaimed（async 版）：返回协程由 registry
        # 在主循环 ensure_future——历史写入完成后才入队触发
        async def _notify() -> None:
            await self.pfc.enqueue_reply(
                scope, self.pfc.get_adapter_key(scope),
                f"后台任务完成: {description[:60]}", summary,
            )
            self.driver.request_cycle()
        return _notify()



class TestDelegationBackgroundIntegration:
    async def test_background_registers_and_notifies_new_turn(self) -> None:
        """无等待者时：完成事件走轮外通知（排入回复队列 + 触发新一轮 + 标记已送达）。"""
        from agent.delegation.delegation_manager import DelegationManager

        mind = _DelegationMind()
        manager = DelegationManager(mind)
        delegation_id = manager.delegate_background("生成图片", scope="user_qq:123")
        assert mind.background_tasks.running("user_qq:123")[0].task_id == delegation_id

        task = manager._background_tasks[delegation_id]
        await asyncio.wait_for(task, timeout=5)
        # 回调经 ensure_future 异步执行：放行协程任务
        for _ in range(6):
            await asyncio.sleep(0)

        # 完成即新 turn：scope 已排入回复队列，并触发新一轮
        assert "user_qq:123" in mind.pfc.pending_user.queue
        mind.driver.request_cycle.assert_called_once()
        # 事件已标记送达，后续 wait_any 不会重复返回
        result = await mind.background_tasks.wait_any("user_qq:123", timeout=0.1)
        assert result.reason == "timeout"

    async def test_background_claimed_by_suspension(self) -> None:
        """有等待者时：完成事件走轮内会合，不触发轮外通知。"""
        from agent.delegation.delegation_manager import DelegationManager

        mind = _DelegationMind()
        manager = DelegationManager(mind)
        wait_task = asyncio.create_task(
            mind.background_tasks.wait_any("user_qq:123", timeout=5)
        )
        await asyncio.sleep(0.05)  # 确保 wait_any 已登记等待者
        delegation_id = manager.delegate_background("生成图片", scope="user_qq:123")
        bg = manager._background_tasks.get(delegation_id)

        result = await wait_task
        assert result.reason == "completed"
        assert result.completions[0].task_id == delegation_id
        # 轮内会合：不排入回复队列、不触发新一轮
        assert "user_qq:123" not in mind.pfc.pending_user.queue
        mind.driver.request_cycle.assert_not_called()
        if bg is not None:
            await asyncio.wait_for(bg, timeout=5)

    async def test_terminate_background_delegation(self) -> None:
        """AI 终止后台委托：killer 线程安全桥回主循环 cancel，按取消终态完成并通知。"""
        from agent.delegation.delegation_manager import DelegationManager

        mind = _DelegationMind()
        manager = DelegationManager(mind)
        # 让子代理持续运行直到被终止
        async def _slow_reflect(*a, **k) -> str:
            await asyncio.sleep(30)
            return "迟到的结果"
        mind.reflect = AsyncMock(side_effect=_slow_reflect)
        delegation_id = manager.delegate_background("长任务", scope="user_qq:123")
        await asyncio.sleep(0.05)
        assert len(mind.background_tasks.running("user_qq:123")) == 1

        result = await asyncio.to_thread(
            mind.background_tasks.terminate, "user_qq:123", delegation_id)
        assert result["ok"] and result["terminated"]
        bg = manager._background_tasks.get(delegation_id)
        if bg is not None:
            await asyncio.wait_for(bg, timeout=5)
        for _ in range(6):
            await asyncio.sleep(0)

        # 取消终态完成 + 轮外通知照常送达
        completed = mind.background_tasks.completed("user_qq:123")
        assert completed and not completed[0].success
        assert "user_qq:123" in mind.pfc.pending_user.queue

    async def test_check_background_tasks_tool(self) -> None:
        """check_background_tasks 工具返回运行中与已完成任务快照。"""
        import json

        from agent.mind.tools import background

        mind = _DelegationMind()
        background.mind_port.set(mind)
        mind.background_tasks.register("_global", "delegation", "生成图片")

        try:
            result = json.loads(await background.check_background_tasks())
            assert len(result["running"]) == 1
            assert result["running"][0]["description"] == "生成图片"
        finally:
            background.mind_port.unbind()
