"""后台子进程看护（child_guard）单元测试：登记 / 清扫 / 关停终止。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import suppress
from unittest.mock import Mock, call

import psutil
import pytest

from entities.filesystem import child_guard


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    monkeypatch.setattr(child_guard, "_registry_path",
                        lambda: tmp_path / "shell_children.json")
    return tmp_path / "shell_children.json"


def _spawn_sleeper() -> subprocess.Popen:
    """起一个长睡子进程（独立进程组，模拟后台 shell）。"""
    kwargs: dict = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs,
    )


class TestRegisterUnregister:
    def test_roundtrip(self, registry_file):
        child_guard.register_child(424242, "测试任务")
        data = child_guard._load()
        assert "424242" in data
        child_guard.unregister_child(424242)
        assert "424242" not in child_guard._load()

    def test_unregister_missing_is_noop(self, registry_file):
        child_guard.unregister_child(999999)


class TestSweep:
    def test_reused_pid_damaged_records_and_other_live_hosts(self, registry_file, monkeypatch):
        proc = _spawn_sleeper()
        terminate = Mock()
        monkeypatch.setattr(child_guard, "_terminate_group", terminate)
        try:
            child_guard.register_child(proc.pid, "另一个实例")
            data = child_guard._load()
            entry = data[str(proc.pid)]
            assert entry["created"] == psutil.Process(proc.pid).create_time()
            owner = psutil.Process().parent()
            assert owner
            entry.update(boot_id=owner.pid, boot_created=owner.create_time())
            child_guard._save(data)
            assert child_guard.sweep_stale_children() == child_guard.terminate_all_children() == 0
            assert child_guard._load() == data

            entry["created"] -= 3600
            entry["boot_id"] = 999999999
            data.update({"bad": None, "7": {"pid": "abc"}, "12": {"pid": 12}})
            child_guard._save(data)
            assert child_guard.sweep_stale_children() == 0 and child_guard._load() == {}
            terminate.assert_not_called()
            assert proc.poll() is None
        finally:
            proc.kill()
            proc.wait()

    def test_stale_group_swept(self, registry_file):
        """上次实例遗留的活进程组被终止并清账。"""
        proc = _spawn_sleeper()
        try:
            child_guard.register_child(proc.pid, "孤儿任务")
            # 伪装成上次实例登记（boot_id 不同）
            data = child_guard._load()
            data[str(proc.pid)]["boot_id"] = 999999999
            child_guard._save(data)

            swept = child_guard.sweep_stale_children()
            assert swept == 1
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.1)
            assert proc.poll() is not None
            assert str(proc.pid) not in child_guard._load()
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_dead_entry_cleaned_without_kill(self, registry_file):
        """登记里已死的组只清账，不算清扫数。"""
        child_guard.register_child(999999, "幽灵")
        assert child_guard.sweep_stale_children() == 0
        assert child_guard._load() == {}

    def test_current_boot_entry_kept(self, registry_file):
        """本次启动登记的活进程组不干预（等待线程在管）。"""
        proc = _spawn_sleeper()
        try:
            child_guard.register_child(proc.pid, "本次实例的")
            assert child_guard.sweep_stale_children() == 0
            assert str(proc.pid) in child_guard._load()
            assert proc.poll() is None  # 进程未被清扫波及
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


class TestTerminateAll:
    def test_leader_reaped_during_status_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """组长在两次查询间被回收，残留成员、组号复用和身份未知必须分别处理。"""
        leader = Mock(pid=3401)
        leader.is_running.return_value = True
        leader.status.side_effect = psutil.NoSuchProcess(leader.pid)
        lookup = Mock()
        send = Mock()
        monkeypatch.setattr(child_guard, "signal_process_group", send)
        monkeypatch.setattr(child_guard.psutil, "Process", lookup)

        lookup.side_effect = psutil.NoSuchProcess(leader.pid)
        child_guard._finish_posix_group(leader, 630., 1., force_signal=9)
        send.side_effect = ProcessLookupError
        child_guard._finish_posix_group(leader, 630., 1., force_signal=9)
        assert send.call_args_list == [call(leader.pid, 9), call(leader.pid, 9)]

        send.reset_mock()
        lookup.side_effect = None
        lookup.return_value.create_time.return_value = 631.
        child_guard._finish_posix_group(leader, 630., 1., force_signal=9)
        lookup.side_effect = psutil.AccessDenied(leader.pid)
        with pytest.raises(psutil.AccessDenied):
            child_guard._finish_posix_group(leader, 630., 1., force_signal=9)
        send.assert_not_called()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 进程组")
    def test_group_leader_exits_before_term_ignoring_member(self, registry_file):
        def live(process: psutil.Process) -> bool:
            try:
                return process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
            except psutil.NoSuchProcess:
                return False

        child_code = ("import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                      "print(os.getpid(),flush=True); time.sleep(30)")
        leader_code = ("import sys,subprocess,time; "
                       f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); time.sleep(30)")
        proc = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True, stdout=subprocess.PIPE)
        member = None
        try:
            member = psutil.Process(int(proc.stdout.readline()))
            child_guard.register_child(proc.pid, "同组子进程")
            assert child_guard.terminate_all_children() == 1
            proc.wait(timeout=5)
            deadline = time.monotonic() + 5
            while live(member):
                assert time.monotonic() < deadline
                time.sleep(.05)
            member = None
            assert not child_guard._load()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if member is not None:
                with suppress(psutil.NoSuchProcess):
                    member.kill()
            proc.stdout.close()

    def test_shutdown_terminates_live_children(self, registry_file):
        """关停清扫终止在册子进程并清空登记。"""
        proc = _spawn_sleeper()
        try:
            child_guard.register_child(proc.pid, "关停对象")
            killed = child_guard.terminate_all_children()
            assert killed == 1
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.1)
            assert proc.poll() is not None
            assert child_guard._load() == {}
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_no_children_zero(self, registry_file):
        assert child_guard.terminate_all_children() == 0
