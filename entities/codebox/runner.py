"""代码编排子进程引导（纯标准库自包含，严禁仓库内导入——按文件路径直接执行）。

父进程（sandbox.py）经 stdin/stdout JSON 行协议与本模块通信；脚本的 print
输出被包装为输出帧，工具调用经 tools 代理阻塞式往返。协议：

  child→parent: {"f":"out","text"} 打印 / {"f":"err","text"} stderr /
                {"f":"call","id":n,"tool":name,"args":{...}} 工具调用 /
                {"f":"done","ok":bool,"error":str|None} 收尾（最后一帧）
  parent→child: {"f":"ret","id":n,"ok":bool,"result"|"error":str}

资源上限在 exec 后由本模块自设（ANELF_CODEBOX_MEM_MB / ANELF_CODEBOX_CPU_S），
避免 preexec_fn 在 fork 后执行 Python 的锁风险；Windows 无 resource 模块跳过。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from collections.abc import Callable
from io import StringIO
from typing import Any

# 单行输出帧上限：父进程 StreamReader 缓冲有限，超长行按片切分
_FRAME_TEXT_CHUNK = 60000

_real_stdout = sys.stdout
_send_lock = threading.Lock()


def _apply_limits() -> None:
    """POSIX 资源上限（地址空间 + CPU 时间）；不支持的平台静默跳过。"""
    if sys.platform != "win32":
        try:
            import resource
        except ImportError:
            return
        mem = int(os.environ.get("ANELF_CODEBOX_MEM_MB", "1024")) * 1024 * 1024
        cpu = int(os.environ.get("ANELF_CODEBOX_CPU_S", "180"))
        for limit, value in ((resource.RLIMIT_AS, mem), (resource.RLIMIT_CPU, cpu)):
            try:
                resource.setrlimit(limit, (value, value))
            except (ValueError, OSError):
                pass  # macOS 对 RLIMIT_AS 支持差，失败不阻断（墙钟超时仍在）


def _send(frame: dict) -> None:
    with _send_lock:
        _real_stdout.write(json.dumps(frame, ensure_ascii=False) + "\n")
        _real_stdout.flush()


class _FrameWriter:
    """把 print/stderr 文本包装为输出帧（行缓冲 + 超长切片 + 线程安全）。"""

    def __init__(self, kind: str) -> None:
        self._kind = kind
        self._buf = StringIO()
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:
            start = 0
            while start < len(text):
                end = min(len(text), start + _FRAME_TEXT_CHUNK - self._buf.tell())
                newline = text.find("\n", start, end)
                if newline >= 0:
                    end = newline + 1
                self._buf.write(text[start:end])
                if newline >= 0 or self._buf.tell() >= _FRAME_TEXT_CHUNK:
                    self._emit()
                start = end
        return len(text)

    def flush(self) -> None:
        with self._lock:
            if self._buf.tell():
                self._emit()

    def _emit(self) -> None:
        _send({"f": self._kind, "text": self._buf.getvalue()})
        self._buf.seek(0)
        self._buf.truncate()


class ToolError(RuntimeError):
    """工具调用失败（message 即工具侧错误文本，含修复指引）。"""

    def __init__(self, message: str, *, call_id: int = 0) -> None:
        super().__init__(message)
        self.call_id = call_id


def _interactive_blocked(*_args, **_kwargs):
    raise RuntimeError("脚本内不可交互输入（input() 已禁用）；需要用户输入请在脚本外进行")


class _ToolsProxy:
    """tools 代理：属性即工具名，调用即一次协议往返（阻塞等待父进程执行）。

    成功返回工具结果字符串；失败抛 ToolError（可 try/except 捕获后继续）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sequence = 0

    def __getattr__(self, name: str) -> Callable[..., str]:
        if name.startswith("_"):
            raise AttributeError(name)

        def _call(**kwargs: Any) -> str:
            return self._invoke(name, kwargs)

        return _call

    def _invoke(self, name: str, kwargs: dict[str, Any]) -> str:
        # 一个 stdin 对应一次完整往返，多线程脚本也不能读走其他调用的回执。
        with self._lock:
            call_id = self._sequence + 1
            _send({"f": "call", "id": call_id, "tool": name, "args": kwargs})
            self._sequence = call_id
            line = sys.stdin.readline()
        if not line:
            raise ToolError("与宿主的连接已断开（运行被终止）")
        frame = json.loads(line)
        if frame.get("id") != call_id:
            raise ToolError("子调用回执序号不匹配，请先核对实际状态")
        if frame.get("ok"):
            return frame.get("result", "")
        raise ToolError(frame.get("error") or "工具调用失败", call_id=call_id)

    def list(self, name: str = "") -> str:
        """空参返回可用目录，点名时返回该工具当前的完整 JSON 参数声明。"""
        return self._invoke("__list__", {"name": name})


def main() -> int:
    # 宿主建立进程树归属后才允许执行脚本。
    if json.loads(sys.stdin.readline()).get("f") != "start":
        return 1
    _apply_limits()
    sys.stdout = _FrameWriter("out")
    sys.stderr = _FrameWriter("err")
    script_path = sys.argv[1]
    with open(script_path, encoding="utf-8") as fh:
        source = fh.read()
    globals_ns = {
        "__name__": "__main__",
        "tools": _ToolsProxy(),
        "ToolError": ToolError,
        "input": _interactive_blocked,
    }
    error = None
    failed_call = 0
    try:
        exec(compile(source, script_path, "exec"), globals_ns)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            error = traceback.format_exc(limit=8)
    except ToolError as exc:
        failed_call = exc.call_id
        error = traceback.format_exc(limit=8)
    except BaseException:
        error = traceback.format_exc(limit=8)
    sys.stdout.flush()
    sys.stderr.flush()
    _send({"f": "done", "ok": error is None, "error": error, "failed_call": failed_call})
    return 0 if error is None else 1


if __name__ == "__main__":
    sys.exit(main())
