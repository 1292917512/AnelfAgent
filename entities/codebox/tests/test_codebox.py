"""代码编排（entities/codebox）测试：工具桥单测 + 子进程端到端。

端到端用真实子进程跑脚本（注册表挂测试专用工具，审批门换自动放行替身），
覆盖：循环/条件编排、失败捕获续跑、排除清单、未知工具、上限、截断、超时强杀。
"""

import asyncio
import json
import time

import pytest

from core.entity import EntityRegistry, ToolParam
from entities.codebox import bridge, sandbox

_TEST_TOOLS_REGISTERED = False


def _ensure_test_tools() -> None:
    """注册测试专用工具（幂等；名称带 codebox_test_ 前缀防碰撞）。"""
    global _TEST_TOOLS_REGISTERED
    if _TEST_TOOLS_REGISTERED:
        return

    async def _echo(text: str = "") -> str:
        return f"echo:{text}"

    async def _fail() -> str:
        raise ValueError("故意失败")

    async def _big() -> str:
        return "x" * 30000

    EntityRegistry.register_tool(
        "codebox_test_echo", _echo, "测试回显", group="codebox_test",
        params=[ToolParam(name="text", description="文本", type="string", required=False)])
    EntityRegistry.register_tool(
        "codebox_test_fail", _fail, "测试故意失败", group="codebox_test")
    EntityRegistry.register_tool(
        "codebox_test_big", _big, "测试超长输出", group="codebox_test")
    _TEST_TOOLS_REGISTERED = True


@pytest.fixture()
def gate(monkeypatch):
    """审批门替身（默认自动放行；calls 记录每次审批请求）。"""
    from agent.approval.types import ApprovalResult

    class _FakeGate:
        def __init__(self) -> None:
            self.decision = ApprovalResult(True, "rule_allow")
            self.calls: list = []

        async def check(self, **kwargs):
            self.calls.append(kwargs)
            return self.decision

    fake = _FakeGate()
    monkeypatch.setattr("agent.approval.get_approval_gate", lambda: fake)
    return fake


@pytest.fixture()
def ws(tmp_path) -> str:
    """脚本工作目录隔离到 tmp（不碰真实 workspace）。"""
    return str(tmp_path)


# ------------------------------------------------------------------
# 工具桥（无子进程）
# ------------------------------------------------------------------

class TestDispatch:
    async def test_invalid_timeout_suggests_registered_field_without_running(self) -> None:
        from entities.codebox.tools import run_python

        result = json.loads(await EntityRegistry.execute_tool(
            run_python.__name__, json.dumps({"code": "raise AssertionError('unexpected')", "code_timeout": 10})))
        assert result["code"] == "TOOL_ARGUMENTS_INVALID" and result["retryable"] is False
        assert result["outcome"] == "not_started"
        assert result["suggested_params"] == {"code_timeout": "timeout"}

    async def test_script_threads_receive_their_own_results(self, gate, ws: str) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "with ThreadPoolExecutor(4) as pool:\n"
            "    values = list(pool.map(lambda i: tools.codebox_test_echo(text=str(i)), range(10)))\n"
            "assert values == ['echo:' + str(i) for i in range(10)]\n"
            "print('paired')", workspace_root=ws)
        assert result.endswith("paired")

    async def test_background_script_stop_preserves_prior_effect(self, gate, ws: str, monkeypatch) -> None:
        from agent.messages import build_entity_scope
        from agent.mind.background.tasks import BackgroundTaskRegistry
        from core.cancellation import ExecutionSignal, execution_signal, get_execution_signal
        from entities import _sdk
        from entities.codebox.tools import run_python

        scope = build_entity_scope("user", "webui", "codebox")
        owner = ExecutionSignal(scope, "primary")
        running = asyncio.Event()
        registry = BackgroundTaskRegistry()
        monkeypatch.setattr(_sdk, "get_background_registry", lambda: registry)
        monkeypatch.setattr(_sdk, "get_owner_scope", lambda: scope)
        monkeypatch.setattr("entities.filesystem.paths.get_workspace_root", lambda: ws)
        _ensure_test_tools()

        async def hold() -> str:
            signal = get_execution_signal()
            assert signal is not None and signal is not owner
            running.set()
            await signal.wait()
            return "stopped"

        EntityRegistry.register_tool("codebox_test_hold", hold, "暂停", group="codebox_test")
        try:
            with execution_signal(owner):
                result = json.loads(await run_python(
                    "tools.codebox_test_echo(text='first')\nprint('saved')\ntools.codebox_test_hold()",
                    run_in_background=True))
                task_id = result["task_id"]
                assert result["status"] == "accepted" and registry.running_for_turn("primary")
                await asyncio.wait_for(running.wait(), 5)
                assert registry.terminate(scope, task_id)["terminated"]
                item, = (await registry.wait_any(scope, 5, task_id=task_id)).completions
                assert not item.success and not owner.cancelled
                evidence = json.loads(item.summary)
                assert evidence["cancelled"] and evidence["outcome"] == "unknown"
                assert evidence["receipts"][0]["status"] == "ok"
                assert evidence["output_so_far"] == "saved"
        finally:
            await registry.close()
            EntityRegistry.unregister("codebox_test_hold")

    async def test_nested_receipts_retain_completed_work_and_diagnosis(self, gate, ws: str) -> None:
        _ensure_test_tools()
        result = json.loads(await sandbox.run_script(
            "import json\n"
            "schema = json.loads(tools.list('codebox_test_echo'))\n"
            "assert 'text' in schema['parameters']['properties']\n"
            "tools.codebox_test_echo(text='private-input')\n"
            "tools.codebox_test_fail()\n", workspace_root=ws))
        assert result["outcome"] == "incomplete" and result["retryable"] is False
        assert result["call_counts"] == {"lookup": 1, "ok": 1, "error": 1}
        assert result["receipts"][1] == {"step": 2, "tool": "codebox_test_echo", "status": "ok"}
        assert "private-input" not in str(result["receipts"])
        assert len(result["cause_call_id"]) == 32

    async def test_exit_after_many_operations_returns_bounded_evidence(self, gate, ws: str) -> None:
        _ensure_test_tools()
        result = json.loads(await sandbox.run_script(
            "for _ in range(15): tools.codebox_test_echo()\nraise SystemExit(3)", workspace_root=ws))
        assert result["outcome"] == "incomplete" and result["omitted_calls"] == 3
        assert result["receipts"][0]["step"] == 4 and result["call_counts"] == {"ok": 15}

    async def test_successful_script_returns_complete_machine_readable_handles(self, gate, ws: str) -> None:
        from core.tool_results import pending_task_ids, tool_result_status

        async def accept(batch: int) -> str:
            return json.dumps({"status": "accepted", "pending_ids": [f"{batch}-{i}" for i in range(8)]})

        EntityRegistry.register_tool("codebox_test_many", accept, group="codebox_test",
                                     params=[ToolParam(name="batch", description="批次", type="integer", required=True)])
        try:
            result = json.loads(await sandbox.run_script(
                "for i in range(3): tools.codebox_test_many(batch=i)\nprint('submitted')", workspace_root=ws))
        finally:
            EntityRegistry.unregister("codebox_test_many")
        assert "submitted" in result["output"] and tool_result_status(result) == "accepted"
        assert pending_task_ids(result) == tuple(f"{batch}-{i}" for batch in range(3) for i in range(8))

    async def test_early_task_id_survives_later_calls(self, gate, ws: str) -> None:
        _ensure_test_tools()

        async def accept() -> str:
            return json.dumps({"status": "accepted", "task_id": "task-early"})

        EntityRegistry.register_tool("codebox_test_accept", accept, group="codebox_test")
        try:
            result = json.loads(await sandbox.run_script(
                "tools.codebox_test_accept()\n"
                "for _ in range(14): tools.codebox_test_echo()\n"
                "tools.codebox_test_echo(wrong_arg=True)", workspace_root=ws))
        finally:
            EntityRegistry.unregister("codebox_test_accept")
        assert result["pending_ids"] == ["task-early"]
        assert result["call_counts"] == {"accepted": 1, "ok": 14, "not_started": 1}
        assert len(result["receipts"]) == 12 and result["omitted_calls"] == 4

    async def test_excluded_tool_rejected(self, gate) -> None:
        _ensure_test_tools()
        result = await bridge.dispatch("send_message", {"text": "x"}, 8000)
        assert result["ok"] is False
        assert "不可用" in result["error"]
        assert gate.calls == []  # 排除清单在审批门之前

    async def test_approval_denied_blocks_execution(self, gate) -> None:
        from agent.approval.types import ApprovalResult
        _ensure_test_tools()
        gate.decision = ApprovalResult(False, "denied", "rule blocked")
        result = await bridge.dispatch("codebox_test_echo", {"text": "hi"}, 8000)
        assert result["ok"] is False
        assert "rule blocked" in result["error"]
        assert gate.calls[0]["tool_name"] == "codebox_test_echo"
        assert "channel" not in gate.calls[0]

    async def test_approval_gate_failure_blocks_execution(self, gate, monkeypatch) -> None:
        _ensure_test_tools()

        async def _boom(**kwargs):
            raise RuntimeError("gate down")

        gate.check = _boom
        result = await bridge.dispatch("codebox_test_echo", {"text": "hi"}, 8000)
        assert result["ok"] is False and "未执行" in result["error"]

    async def test_tool_error_json_is_failure(self, gate) -> None:
        _ensure_test_tools()
        result = await bridge.dispatch("codebox_test_fail", {}, 8000)
        assert result["ok"] is False
        assert "故意失败" in result["error"]
        assert result["ledger"]["ok"] is False

    async def test_result_limit_reports_completed_operation(self, gate) -> None:
        _ensure_test_tools()
        result = await bridge.dispatch("codebox_test_big", {}, 8000)
        assert result["ok"] is False
        error = json.loads(result["error"])
        assert error["code"] == "CODEBOX_RESULT_LIMIT"
        assert error["outcome"] == "completed"
        assert error["retryable"] is False

    @pytest.mark.parametrize("failure", [{"success": False, "message": "failed"}, {"ok": False, "stderr": "failed"}])
    async def test_failure_contract_matches_direct_tools(self, gate, monkeypatch, failure) -> None:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(EntityRegistry, "execute_tool", AsyncMock(return_value=json.dumps(failure)))
        result = await bridge.dispatch("codebox_test_echo", {}, 8000)
        assert result["ok"] is False
        assert result["ledger"]["ok"] is False

    async def test_catalog_lists_callable_excludes_output(self, gate) -> None:
        _ensure_test_tools()
        result = await bridge.dispatch("__list__", {}, 8000)
        assert result["ok"] is True
        catalog = json.loads(result["result"])
        names = [e["name"] for e in catalog]
        assert "codebox_test_echo" in names
        assert "send_message" not in names
        assert "run_python" not in names


# ------------------------------------------------------------------
# 子进程端到端
# ------------------------------------------------------------------

class TestRunScript:
    @pytest.mark.parametrize("result_limit", [1024, 8000])
    async def test_file_read_receipt_requires_successful_delivery(
        self, gate, tmp_path, monkeypatch, result_limit,
    ) -> None:
        from core.config import ConfigManager
        from core.conversation_scope import bind_scope, reset_scope
        from entities.filesystem import file_state, tools

        monkeypatch.setattr(tools, "_load_config", lambda: None)
        monkeypatch.setattr(tools, "_ws_root", lambda: str(tmp_path))
        monkeypatch.setattr(tools, "_SANDBOX", True)
        ConfigManager.set("codebox_max_result_chars", result_limit)
        fp = tmp_path / "script.txt"
        fp.write_text("alpha\n" + "x" * 2000, encoding="utf-8")
        token = bind_scope("codebox-receipt")
        try:
            output = await sandbox.run_script(
                "try:\n"
                "    tools.read_file(file_path='script.txt')\n"
                "except ToolError:\n"
                "    pass\n"
                "print(tools.edit_file(file_path='script.txt', old_string='alpha', new_string='beta'))\n",
                workspace_root=str(tmp_path),
            )
            assert fp.read_text(encoding="utf-8").startswith("beta" if result_limit == 8000 else "alpha")
            if result_limit == 1024:
                assert "尚未读取" in output
            else:
                assert "文件编辑成功" in output or '"ok": true' in output
        finally:
            reset_scope(token)
            file_state.clear_scope("codebox-receipt")

    async def test_script_can_parse_large_json_and_return_only_summary(self, gate, ws, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        payload = json.dumps({"rows": [{"id": i, "text": "x" * 200} for i in range(100)]})
        monkeypatch.setattr(EntityRegistry, "execute_tool", AsyncMock(return_value=payload))
        result = await sandbox.run_script(
            "import json\nrows = json.loads(tools.codebox_test_rows())['rows']\n"
            "print('sum:', sum(row['id'] for row in rows))\n", workspace_root=ws)
        assert "sum: 4950" in result
        assert len(result) < 200

    async def test_timeout_includes_time_waiting_for_tool(self, gate, ws, monkeypatch) -> None:
        import asyncio

        async def slow(*args, **kwargs):
            await asyncio.sleep(30)
            return "finished"

        monkeypatch.setattr(EntityRegistry, "execute_tool", slow)
        started = time.monotonic()
        result = json.loads(await sandbox.run_script("print('ready')\ntools.codebox_test_slow()", timeout=1, workspace_root=ws))
        assert time.monotonic() - started < 5
        assert result["outcome"] == "unknown"
        assert result["timed_out"] and result["timeout_seconds"] == 1 and result["output_so_far"] == "ready"
        assert result["pending_tool"] == "codebox_test_slow"
        assert result["calls"] == 1 and result["completed_calls"] == 0
        assert result["retryable"] is False

    async def test_loop_and_conditional(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "total = 0\n"
            "for i in range(5):\n"
            "    r = tools.codebox_test_echo(text=str(i))\n"
            "    total += int(r.split(':')[1])\n"
            "print('sum =', total)\n",
            workspace_root=ws)
        assert result.startswith("[代码编排] 完成：5 次工具调用")
        assert "sum = 10" in result

    async def test_tool_error_caught_and_continue(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "try:\n"
            "    tools.codebox_test_fail()\n"
            "except ToolError as e:\n"
            "    print('caught:', '故意失败' in str(e))\n"
            "print('continued')\n",
            workspace_root=ws)
        assert "caught: True" in result
        assert "continued" in result
        assert "1 次失败" in result

    async def test_excluded_tool_message(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "try:\n"
            "    tools.send_message(text='你好')\n"
            "except ToolError as e:\n"
            "    print('blocked:', '脚本外' in str(e))\n",
            workspace_root=ws)
        assert "blocked: True" in result

    async def test_unknown_tool_carries_registry_hint(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "try:\n"
            "    tools.codebox_test_ech(text='x')\n"
            "except ToolError as e:\n"
            "    print('has suggestion:', 'codebox_test_echo' in str(e))\n",
            workspace_root=ws)
        assert "has suggestion: True" in result

    async def test_tools_list(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script(
            "catalog = tools.list()\n"
            "print('echo' in catalog, 'send_message' in catalog)\n",
            workspace_root=ws)
        assert "True False" in result

    async def test_call_cap(self, gate, ws) -> None:
        from core.config import ConfigManager
        ConfigManager.set("codebox_max_tool_calls", 3)
        _ensure_test_tools()
        result = await sandbox.run_script(
            "for i in range(5):\n"
            "    try:\n"
            "        tools.codebox_test_echo(text=str(i))\n"
            "    except ToolError as e:\n"
            "        print('cap at', i, '上限' in str(e))\n"
            "        break\n",
            workspace_root=ws)
        assert "cap at 3 True" in result

    async def test_output_cap(self, gate, ws) -> None:
        from core.config import ConfigManager
        ConfigManager.set("codebox_output_chars", 200)
        _ensure_test_tools()
        result = await sandbox.run_script(
            "print('head', end='', flush=True)\n"
            "print('-joined')\n"
            "for i in range(50):\n"
            "    print('line', i, 'x' * 30)\n"
            "print('x' * 150000, end='')\n"
            "print('tail')\n",
            workspace_root=ws)
        preview = result.split('\n', 1)[1]
        assert len(preview) <= 200 and preview.count("已截断") == 1
        assert preview.startswith("head-joined\nline 0") and preview.endswith("xtail")

    async def test_unframed_output_is_bounded_and_preserves_prior_calls(self, gate, ws, monkeypatch) -> None:
        _ensure_test_tools()
        get_int = sandbox.get_config_int
        monkeypatch.setattr(sandbox, "get_config_int",
                            lambda key, default: 60 if key == "codebox_output_chars" else get_int(key, default))
        result = await sandbox.run_script(
            "import os\n"
            "tools.codebox_test_echo(text='x')\n"
            "os.write(1, b'42\\n' + b'x' * 1000 + b'\\n')\n"
            "raise RuntimeError('after output')", workspace_root=ws)
        payload = json.loads(result)
        assert payload["call_counts"] == {"ok": 1} and payload["outcome"] == "incomplete"
        assert "42" in payload["output_so_far"] and "已截断" in payload["output_so_far"]
        assert "x" * 61 not in payload["output_so_far"]

    async def test_timeout_kills_runaway(self, gate, ws) -> None:
        _ensure_test_tools()
        started = time.monotonic()
        result = await sandbox.run_script("while True:\n    pass\n",
                                          timeout=1, workspace_root=ws)
        elapsed = time.monotonic() - started
        payload = json.loads(result)
        assert payload["cause"] == "timeout"
        assert elapsed < 15

    async def test_script_exception_returns_traceback(self, gate, ws) -> None:
        _ensure_test_tools()
        result = await sandbox.run_script("raise RuntimeError('自定义崩溃')\n",
                                          workspace_root=ws)
        payload = json.loads(result)
        assert "自定义崩溃" in payload["error"]
        assert "Traceback" in payload["output_so_far"]

    async def test_empty_script_rejected(self, gate, ws) -> None:
        result = await sandbox.run_script("   \n", workspace_root=ws)
        payload = json.loads(result)
        assert payload["cause"] == "param"


@pytest.mark.parametrize("finish", ["timeout", "cancel", "complete"])
async def test_execution_reaps_descendants(ws: str, finish: str) -> None:
    import asyncio
    from pathlib import Path

    import psutil

    code = (
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"Path({ws!r}, f'{{p.pid}}.pid').touch()\n"
        + ("" if finish == "complete" else "time.sleep(30)\n")
    )
    task = asyncio.create_task(sandbox.run_script(code, timeout=2, workspace_root=ws))
    try:
        async with asyncio.timeout(10):
            while (pid_file := next(Path(ws).glob("*.pid"), None)) is None:
                if task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(.01)
            pid = int(pid_file.stem)
            if finish == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                if finish == "timeout":
                    assert json.loads(result)["cause"] == "timeout"
            for _ in range(100):
                try:
                    process = psutil.Process(pid)
                    if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                await asyncio.sleep(.01)
            else:
                process.kill()
                pytest.fail("descendant survived execution cleanup")
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not list((Path(ws) / ".codebox").glob("script-*.py"))
