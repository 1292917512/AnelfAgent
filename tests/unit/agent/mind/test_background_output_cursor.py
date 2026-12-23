"""后台任务增量输出游标（BackgroundTaskRegistry.read_task_output）单元测试。

锁定单游标消费语义：每次读取只返回自上次以来的新增（对齐 dsh job_output）、
字节级精确推进（多字节字符不切断）、跨会话/无文件/不存在的错误路径。
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from agent.mind.background.tasks import BackgroundTaskRegistry
from core.tool_results import extract_error_text


class TestReadTaskOutput:
    async def test_finished_corrupt_output_and_truncation_reach_eof(self, tmp_path) -> None:
        reg = BackgroundTaskRegistry()
        path = tmp_path / "bad.log"
        path.write_bytes(b"a\r\n\xf0X\xe4\xb8")
        tid = reg.register("s", "shell", "build")
        reg.attach_output_file(tid, str(path))
        assert (await reg.read_task_output("s", tid, 2))["delta"] == "a\n"
        second = await reg.read_task_output("s", tid)
        assert second["delta"] == "�X" and second["consumed_bytes"] == 5
        reg.complete(tid, False, "exit")
        tail = await reg.read_task_output("s", tid)
        assert tail["delta"] == "�" and not tail["truncated"] and tail["consumed_bytes"] == 7
        assert (await reg.read_task_output("s", tid))["delta"] == ""
        path.write_bytes(b"new")
        assert (await reg.read_task_output("s", tid))["delta"] == "new"

    async def test_cancelled_read_keeps_bytes_and_parallel_queries_do_not_repeat_them(self, tmp_path, monkeypatch) -> None:
        from agent.mind.background import output

        reg = BackgroundTaskRegistry()
        path = tmp_path / "parallel.log"
        path.write_text("甲乙丙丁", encoding="utf-8")
        tid = reg.register("s", "shell", "build")
        reg.attach_output_file(tid, str(path))
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        original = output.read_output

        def hold(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            return original(*args, **kwargs)

        monkeypatch.setattr(output, "read_output", hold)
        task = asyncio.create_task(reg.read_task_output("s", tid))
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        parts = await asyncio.gather(*(reg.read_task_output("s", tid, 2) for _ in range(3)))
        assert [p["delta"] for p in parts] == ["甲乙", "丙丁", ""]

    async def test_partial_utf8_append_preserves_cursor(self, tmp_path) -> None:
        reg = BackgroundTaskRegistry()
        out = tmp_path / "partial.log"
        encoded = "A中🌍".encode("utf-8")
        out.write_bytes(encoded[:-1])
        tid = reg.register("s", "shell", "t")
        reg.attach_output_file(tid, str(out))
        first = await reg.read_task_output("s", tid)
        assert first["delta"] == "A中"
        assert first["consumed_bytes"] == len("A中".encode("utf-8"))
        with out.open("ab") as stream:
            stream.write(encoded[-1:])
        assert (await reg.read_task_output("s", tid))["delta"] == "🌍"
        assert (await reg.read_task_output("s", tid))["delta"] == ""

    async def test_incremental_reads_return_only_new_output(self, tmp_path) -> None:
        reg = BackgroundTaskRegistry()
        out = tmp_path / "build.log"
        out.write_text("第一段输出\n", encoding="utf-8")
        tid = reg.register("user_qq:1", "shell", "构建")
        reg.attach_output_file(tid, str(out))

        r1 = await reg.read_task_output("user_qq:1", tid)
        assert r1["ok"] and r1["delta"] == "第一段输出\n"

        # 无新增：delta 为空（轮询正常态）
        r2 = await reg.read_task_output("user_qq:1", tid)
        assert r2["ok"] and r2["delta"] == ""

        # 追加后：只返回新增
        out.write_text("第一段输出\n第二段新增\n", encoding="utf-8")
        r3 = await reg.read_task_output("user_qq:1", tid)
        assert r3["delta"] == "第二段新增\n"

    async def test_multibyte_boundary_not_cut(self, tmp_path) -> None:
        """中文/emoji 多字节字符不被切断，游标字节精确。"""
        reg = BackgroundTaskRegistry()
        out = tmp_path / "zh.log"
        out.write_text("你好世界🌍" * 100, encoding="utf-8")
        tid = reg.register("user_qq:1", "shell", "t")
        reg.attach_output_file(tid, str(out))

        # 限制 10 个字符：截断在码点边界
        r1 = await reg.read_task_output("user_qq:1", tid, max_chars=10)
        assert r1["truncated"] is True
        assert len(r1["delta"]) == 10
        assert r1["delta"].endswith(("好", "世", "界", "🌍"))  # 完整码点结尾

        # 第二次从游标继续：consumed_bytes 前进、内容为下一段（非周期内容验证）
        out.write_text("你好世界🌍" + "abcdefghij" + "0123456789", encoding="utf-8")
        reg2 = BackgroundTaskRegistry()
        tid2 = reg2.register("user_qq:1", "shell", "t2")
        reg2.attach_output_file(tid2, str(out))
        a = await reg2.read_task_output("user_qq:1", tid2, max_chars=5)
        b = await reg2.read_task_output("user_qq:1", tid2, max_chars=5)
        assert a["delta"] == "你好世界🌍"
        assert b["delta"] == "abcde"
        assert b["consumed_bytes"] > a["consumed_bytes"]

    async def test_task_not_found(self) -> None:
        reg = BackgroundTaskRegistry()
        r = await reg.read_task_output("user_qq:1", "nope")
        assert not r["ok"] and "不存在" in r["error"]

    async def test_cross_scope_denied(self, tmp_path) -> None:
        reg = BackgroundTaskRegistry()
        out = tmp_path / "a.log"
        out.write_text("x")
        tid = reg.register("user_qq:1", "shell", "t")
        reg.attach_output_file(tid, str(out))
        r = await reg.read_task_output("user_qq:2", tid)
        assert not r["ok"] and "不属于当前会话" in r["error"]

    async def test_no_output_file(self) -> None:
        reg = BackgroundTaskRegistry()
        tid = reg.register("user_qq:1", "delegation", "子代理")
        r = await reg.read_task_output("user_qq:1", tid)
        assert r["ok"] and r["progress"] == {} and not r["done"] and r["task_success"] is None

    @pytest.mark.parametrize("success", [True, False])
    async def test_done_flag_visible(self, tmp_path, success: bool) -> None:
        reg = BackgroundTaskRegistry()
        out = tmp_path / "a.log"
        out.write_text("done-output")
        tid = reg.register("user_qq:1", "shell", "t")
        reg.attach_output_file(tid, str(out))
        summary = "退出码 0" if success else "退出码 1"
        reg.complete(tid, success, summary)
        r = await reg.read_task_output("user_qq:1", tid)
        assert r["ok"] and r["done"] and r["task_success"] is success
        assert r["summary"] == summary and r["delta"] == "done-output"
        assert not extract_error_text(r)

    async def test_attach_unknown_task_noop(self) -> None:
        reg = BackgroundTaskRegistry()
        reg.attach_output_file("ghost", "/tmp/x.log")  # 不抛异常
        assert (await reg.read_task_output("_global", "ghost"))["ok"] is False
