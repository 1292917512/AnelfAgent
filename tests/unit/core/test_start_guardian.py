"""start.sh 守护循环的退出码与信号契约：外层守护（launchd）据此决定是否重拉。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="需要 bash 与 POSIX 信号")

START_SH = Path(__file__).resolve().parents[3] / "start.sh"
GRACEFUL = "-1"  # 替身应用的指令：收到 SIGTERM 后延迟两秒再退出
STDIN_ECHO = "-2"  # 替身应用的指令：读一行标准输入后正常退出

# 替身应用：每次运行取 steps 里的一个退出码（耗尽后沿用最后一个），负数表示上述指令
FAKE_APP = '''
import os, signal, sys, time
from pathlib import Path

root = Path(__file__).resolve().parent
steps = [int(item) for item in (root / "steps").read_text().split()]
count = int((root / "runs").read_text()) + 1 if (root / "runs").exists() else 1
code = steps[min(count, len(steps)) - 1]


def note(event):
    # 信号处理可能重入，每条事件必须在记录时写出。
    with (root / "events").open("ab", buffering=0) as handle:
        handle.write(f"{event} {os.getpid()} {time.monotonic():.3f}\\n".encode("utf-8"))


if code == -1:
    def stop(signum, frame):
        note("term")
        time.sleep(2)
        note("clean-exit")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
(root / "runs").write_text(str(count))
(root / "app.pid").write_text(str(os.getpid()))
if code == -1:
    while True:
        time.sleep(0.1)
if code == -2:
    note(f"stdin {sys.stdin.readline().strip()}")
    sys.exit(0)
sys.exit(code)
'''


class Guardian:
    """在隔离目录里运行真实的 start.sh，由替身应用代替 Agent。"""

    def __init__(self, root: Path, process: subprocess.Popen[str]) -> None:
        self.root = root
        self.process = process

    @property
    def runs(self) -> int:
        marker = self.root / "runs"
        return int(marker.read_text()) if marker.exists() else 0

    def events(self) -> list[str]:
        path = self.root / "events"
        return [line.rsplit(" ", 2)[0] for line in path.read_text().splitlines()] if path.exists() else []

    def event_time(self, index: int) -> float:
        """第 index 条事件被替身应用记下的时刻（monotonic），用于断言信号转发的延迟。"""
        return float((self.root / "events").read_text().splitlines()[index].rsplit(" ", 1)[1])

    def app_pid(self) -> int:
        return int((self.root / "app.pid").read_text())

    def guardian_pid_file(self) -> Path:
        return self.root / "logs" / "anelf_guardian.pid"

    def wait_runs(self, count: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.runs >= count:
                return
            time.sleep(0.05)
        raise AssertionError(f"应用未启动到第 {count} 次，输出:\n{self.output()}")

    def output(self) -> str:
        return self.process.stdout.read() if self.process.stdout else ""

    def expect_exit(self, code: int, timeout: float = 20.0) -> None:
        actual = self.process.wait(timeout)
        assert actual == code, f"守护退出码 {actual}，期望 {code}，输出:\n{self.output()}"


@contextlib.contextmanager
def _guardian(
    tmp_path: Path, steps: str, crash_limit: int | None = None, stdin: int | None = subprocess.DEVNULL,
) -> Iterator[Guardian]:
    root = tmp_path / "中文 project"
    (root / ".venv/bin").mkdir(parents=True)
    os.symlink(sys.executable, root / ".venv/bin/python")
    (root / "web/frontend/dist").mkdir(parents=True)
    (root / "web/frontend/dist/index.html").touch()
    (root / "logs").mkdir()
    (root / "steps").write_text(steps)
    (root / "fake_app.py").write_text(FAKE_APP)
    script = START_SH.read_text(encoding="utf-8")
    if crash_limit is not None:
        # 缩短崩溃保护窗口，避免五次崩溃累计 50 秒的退避
        script, replaced = re.subn(r"^MAX_CRASH_COUNT=\d+", f"MAX_CRASH_COUNT={crash_limit}", script, flags=re.M)
        assert replaced == 1
    (root / "start.sh").write_text(script, encoding="utf-8")
    env = {**os.environ, "ANELF_ENV_READY": "1", "ANELF_LAUNCH_ENTRY": str(root / "fake_app.py")}
    process = subprocess.Popen(
        ["bash", str(root / "start.sh")], cwd=root, env=env, start_new_session=True,
        stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        yield Guardian(root, process)
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def test_clean_stop_exits_zero(tmp_path: Path) -> None:
    with _guardian(tmp_path, "0") as guardian:
        guardian.expect_exit(0)
        assert guardian.runs == 1
        assert not guardian.guardian_pid_file().exists()


def test_restart_request_relaunches_until_clean_stop(tmp_path: Path) -> None:
    with _guardian(tmp_path, "42 0") as guardian:
        guardian.expect_exit(0)
        assert guardian.runs == 2


def test_abnormal_exit_code_reaches_outer_supervisor(tmp_path: Path) -> None:
    with _guardian(tmp_path, "2") as guardian:
        guardian.expect_exit(2)
        assert guardian.runs == 1


def test_external_kill_is_a_stop_not_a_failure(tmp_path: Path) -> None:
    with _guardian(tmp_path, "137") as guardian:
        guardian.expect_exit(0)
        assert guardian.runs == 1


def test_crash_protection_gives_up_without_failure(tmp_path: Path) -> None:
    with _guardian(tmp_path, "134", crash_limit=2) as guardian:
        guardian.expect_exit(0)
        assert guardian.runs == 2
    state = json.loads((guardian.root / "logs" / "crash_state.json").read_text())
    assert (state["exit_code"], state["signal"], state["crash_count"]) == (134, "SIGABRT", 2)


def test_group_sigterm_waits_for_graceful_shutdown(tmp_path: Path) -> None:
    with _guardian(tmp_path, GRACEFUL) as guardian:
        guardian.wait_runs(1)
        os.killpg(guardian.process.pid, signal.SIGTERM)
        guardian.expect_exit(0)
        # 整组信号与守护转发各到达一次，间隔取决于调度：只断言优雅关停恰好一次且未被拉回
        events = guardian.events()
        assert events[0] == "term" and events[-1] == "clean-exit" and set(events) == {"term", "clean-exit"}
        assert guardian.runs == 1
        assert not guardian.guardian_pid_file().exists()


def test_sigterm_to_guardian_alone_reaches_running_app(tmp_path: Path) -> None:
    with _guardian(tmp_path, GRACEFUL) as guardian:
        guardian.wait_runs(1)
        sent = time.monotonic()
        os.kill(guardian.process.pid, signal.SIGTERM)  # launchd 只通知守护本身
        guardian.expect_exit(0)
        assert guardian.events() == ["term", "clean-exit"]
        # 转发失效时应用永远收不到信号、用例会超时；这里只排除明显迟滞，容忍满载机器的调度延迟
        assert guardian.event_time(0) - sent < 5.0
        assert guardian.runs == 1


def test_terminal_interrupt_stops_service(tmp_path: Path) -> None:
    with _guardian(tmp_path, GRACEFUL) as guardian:
        guardian.wait_runs(1)
        os.killpg(guardian.process.pid, signal.SIGINT)  # 终端 Ctrl+C：整个前台进程组
        guardian.expect_exit(0)
        assert guardian.events() == ["term", "clean-exit"]
        assert guardian.runs == 1


def test_app_keeps_terminal_stdin(tmp_path: Path) -> None:
    with _guardian(tmp_path, STDIN_ECHO, stdin=subprocess.PIPE) as guardian:
        assert guardian.process.stdin is not None
        guardian.process.stdin.write("hello from terminal\n")
        guardian.process.stdin.flush()
        guardian.expect_exit(0)
        assert guardian.events() == ["stdin hello from terminal"]
