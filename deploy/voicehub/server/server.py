# -*- coding: utf-8 -*-
"""VoiceHub 编排器（端口 10096）——兼容旧 FunASR /transcribe 契约。
决策链：ffmpeg → MOSS 转写+分离（主路径, :10100）→ ERes2NetV2/CAM++ 声纹(ONNX)。
MOSS 失败自动回退旧链：pyannote 分离(:10098) → SenseVoice ASR(:10099)。
低质量段 vector=None；分离失败回退单段。声纹匹配(is_miaomiao/unknown 门控)在 Agent 侧（持有说话人库）。

worker 生命周期（按需唤醒 / 空闲休眠）：三个 worker 仍是 NSSM 服务、开机自启，但启动只起进程
不加载模型；编排器调用前确保 worker 醒着（未醒则 sc start 并等 /health），
超过 VOICEHUB_IDLE_SEC 秒无调用则停服务，进程与显存全部释放。
"""
import gc
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

os.environ["PATH"] = r"D:\ServicesCenter\tools\ffmpeg\bin;" + r"D:\ServicesCenter\tools\ffmpeg-shared\bin;" + os.environ.get("PATH", "")
import httpx
import soundfile as sf
import uvicorn
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from embedder import Embedder

FFMPEG = r"D:\ServicesCenter\tools\ffmpeg\bin\ffmpeg.exe"
MOSS_URL = "http://127.0.0.1:10100/transcribe_diarize"
MOSS_HEALTH = "http://127.0.0.1:10100/health"
DIARIZE_URL = "http://127.0.0.1:10098/diarize"
ASR_URL = "http://127.0.0.1:10099/asr"
GPU_TARGETS = {"moss": "http://127.0.0.1:10100", "asr": "http://127.0.0.1:10099", "diarize": "http://127.0.0.1:10098"}
SERVICE_NAMES = {"moss": "AnelfMoss", "asr": "AnelfAsr", "diarize": "AnelfDiarize"}
IDLE_SEC = float(os.environ.get("VOICEHUB_IDLE_SEC", "600"))
WAKE_TIMEOUT_S = 90.0
ERES_ONNX = r"D:\ServicesCenter\voicehub\models\onnx\eres2netv2.onnx"
CAMP_ONNX = r"D:\ServicesCenter\voicehub\models\onnx\campplus.onnx"

app = FastAPI()
_embedder = None
_emb_lock = threading.Lock()
_infer_lock = threading.Lock()


class WorkerManager:
    """按需唤醒 / 空闲休眠：休眠＝停服务（进程与显存全释放），唤醒＝sc start 后等 /health 就绪。"""

    def __init__(self) -> None:
        self.idle_sec = IDLE_SEC
        self._last_used = {name: time.monotonic() for name in SERVICE_NAMES}
        self._lock = threading.Lock()

    def awake(self, name: str) -> bool:
        try:
            return httpx.get(GPU_TARGETS[name] + "/health", timeout=2, trust_env=False).status_code == 200
        except Exception:
            return False

    @staticmethod
    def _sc(action: str, name: str) -> None:
        subprocess.run(["sc", action, SERVICE_NAMES[name]], capture_output=True, timeout=60)

    def wake(self, name: str) -> None:
        if self.awake(name):
            return
        self._sc("start", name)
        deadline = time.monotonic() + WAKE_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.awake(name):
                print("[orch] %s woke up" % name, flush=True)
                return
            time.sleep(0.5)
        raise RuntimeError("%s wake timeout" % name)

    def touch(self, name: str) -> None:
        with self._lock:
            self._last_used[name] = time.monotonic()

    def sleep(self, name: str) -> bool:
        """停服务并等端口关闭；返回是否原本醒着。"""
        if not self.awake(name):
            return False
        self._sc("stop", name)
        deadline = time.monotonic() + 60
        while self.awake(name) and time.monotonic() < deadline:
            time.sleep(0.5)
        print("[orch] %s asleep" % name, flush=True)
        return True

    def state(self, name: str) -> dict:
        out = {"awake": False, "idle_sec": round(self.idle_sec)}
        try:
            r = httpx.get(GPU_TARGETS[name] + "/health", timeout=2, trust_env=False)
        except Exception:
            return out
        if r.status_code != 200:
            out["error"] = "http %d" % r.status_code
            return out
        try:
            out.update(r.json())
        except Exception:
            pass
        out["awake"] = True
        return out

    def _sleep_idle(self) -> None:
        with _infer_lock:  # 转写进行中不休眠
            now = time.monotonic()
            with self._lock:
                idle = [n for n in SERVICE_NAMES if now - self._last_used[n] >= self.idle_sec]
            for name in idle:
                try:
                    self.sleep(name)
                except Exception as e:
                    print("[orch] %s sleep fail: %r" % (name, e), flush=True)

    def _loop(self) -> None:
        while True:
            time.sleep(30)
            try:
                self._sleep_idle()
            except Exception as e:
                print("[orch] idle monitor error: %r" % e, flush=True)

    def start(self) -> None:
        threading.Thread(target=self._loop, name="worker-idle", daemon=True).start()


_workers = WorkerManager()


def get_embedder():
    global _embedder
    if _embedder is None:
        with _emb_lock:
            if _embedder is None:
                for path in (ERES_ONNX, CAMP_ONNX):
                    if os.path.exists(path):
                        try:
                            _embedder = Embedder(path)
                            print("[orch] embedder loaded %s dim=%d" % (path, _embedder.dim), flush=True)
                            break
                        except Exception as e:
                            print("[orch] embedder fail %s: %r" % (path, e), flush=True)
                if _embedder is None:
                    print("[orch] NO embedder available", flush=True)
    return _embedder


def to_wav16k(src, dst):
    r = subprocess.run([FFMPEG, "-y", "-i", src, "-ar", "16000", "-ac", "1", "-f", "wav", dst],
                       capture_output=True)
    return r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0


def parse_source_time(s):
    if not s:
        return None
    s = str(s).strip()
    if s.isdigit():
        return int(s)
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def moss_transcribe(wav):
    """主路径：MOSS 单模型转写+说话人分离。返回 (turns, asr_results)；失败抛异常由调用方回退。"""
    _workers.wake("moss")
    try:
        with httpx.Client(timeout=1800, trust_env=False) as c:
            r = c.post(MOSS_URL, json={"wav": wav})
            if r.status_code != 200:
                raise RuntimeError("moss http %d: %s" % (r.status_code, r.text[:200]))
            segs = r.json().get("segments", [])
        if not segs:
            raise RuntimeError("moss returned empty segments")
        turns = [{"start": float(s["start"]), "end": float(s["end"]),
                  "speaker": s.get("speaker", "S0")} for s in segs]
        asr_results = [{"text": s.get("text", "") or ""} for s in segs]
        return turns, asr_results
    finally:
        _workers.touch("moss")


def legacy_transcribe(wav, dur):
    """回退旧链：pyannote 分离 + SenseVoice ASR。返回 (turns, asr_results)。"""
    turns = []
    try:
        _workers.wake("diarize")
        with httpx.Client(timeout=600, trust_env=False) as c:
            r = c.post(DIARIZE_URL, json={"wav": wav})
            if r.status_code == 200:
                turns = r.json().get("turns", [])
    except Exception as e:
        print("[orch] diarize fail: %r" % e, flush=True)
    finally:
        _workers.touch("diarize")
    if not turns:
        turns = [{"start": 0.0, "end": dur, "speaker": "S0"}]
    asr_results = []
    try:
        _workers.wake("asr")
        with httpx.Client(timeout=600, trust_env=False) as c:
            r = c.post(ASR_URL, json={"wav": wav, "turns": turns})
            if r.status_code == 200:
                asr_results = r.json().get("results", [])
    except Exception as e:
        print("[orch] asr fail: %r" % e, flush=True)
    finally:
        _workers.touch("asr")
    return turns, asr_results


@app.get("/health")
def health():
    emb = get_embedder()
    moss_awake = moss_loaded = False
    try:
        with httpx.Client(timeout=5, trust_env=False) as c:
            mh = c.get(MOSS_HEALTH).json()
            moss_awake = bool(mh.get("ok"))
            moss_loaded = bool(mh.get("loaded"))
    except Exception:
        pass
    return {"ok": True, "embedder": emb is not None,
            "dim": emb.dim if emb else 0, "moss": moss_awake, "moss_loaded": moss_loaded}


@app.post("/transcribe")
def transcribe(file: UploadFile = File(...), source_time: str = Form("")):
    # 同步 def：全程阻塞工作（ffmpeg/soundfile/同步 httpx/ONNX 推理）经 FastAPI
    # 线程池执行，async 写法会把事件循环冻结整个转写周期（含 /health 无响应）
    t0 = time.time()
    tmpdir = tempfile.mkdtemp(prefix="vh_")
    ext = os.path.splitext(file.filename or "")[1] or ".wav"
    src = os.path.join(tmpdir, "input" + ext)
    wav = os.path.join(tmpdir, "audio.wav")
    try:
        data = file.file.read()
        with open(src, "wb") as f:
            f.write(data)
        if not to_wav16k(src, wav):
            return JSONResponse({"error": "ffmpeg convert failed"}, status_code=400)
        audio, sr = sf.read(wav, dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        dur = len(audio) / sr if sr else 0.0
        with _infer_lock:
            # 1) 转写+分离：MOSS 主路径，失败回退旧链
            engine = "moss"
            try:
                turns, asr_results = moss_transcribe(wav)
            except Exception as e:
                print("[orch] moss fail, fallback to legacy: %r" % e, flush=True)
                engine = "legacy"
                turns, asr_results = legacy_transcribe(wav, dur)
            # 2) 声纹（ONNX 独立模块，逐 turn）
            emb = get_embedder()
            src_ms = parse_source_time(source_time)
            segments = []
            for i, t in enumerate(turns):
                start_ms = int(float(t["start"]) * 1000)
                end_ms = int(float(t["end"]) * 1000)
                text, emotion, events = "", None, []
                if i < len(asr_results):
                    ar = asr_results[i]
                    text = ar.get("text", "") or ""
                    emotion = ar.get("emotion")
                    events = ar.get("events") or []
                vec = None
                if emb is not None:
                    try:
                        v = emb.embed(wav, float(t["start"]), float(t["end"]))
                        if v is not None:
                            vec = [float(x) for x in v.tolist()]
                    except Exception as e:
                        print("[orch] embed fail: %r" % e, flush=True)
                seg = {"start_ms": start_ms, "end_ms": end_ms, "text": text,
                       "vector": vec, "speaker": t.get("speaker")}
                if emotion:
                    seg["emotion"] = emotion
                if events:
                    seg["events"] = events
                if src_ms is not None:
                    seg["abs_start_ms"] = src_ms + start_ms
                    seg["abs_end_ms"] = src_ms + end_ms
                segments.append(seg)
        if not segments:
            segments = [{"start_ms": 0, "end_ms": int(dur * 1000), "text": "", "vector": None}]
        return JSONResponse({"file": os.path.basename(file.filename or "input"),
                             "num_segments": len(segments),
                             "engine": engine,
                             "process_time_s": round(time.time() - t0, 2),
                             "segments": segments})
    except Exception as e:
        return JSONResponse({"error": str(e)[-2000:]}, status_code=500)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.get("/gpu/status")
def gpu_status():
    """聚合各 worker 的休眠/加载状态（供前端启停面板展示；只探测，不唤醒）。"""
    out = {"embedder": {"loaded": _embedder is not None}}
    for name in GPU_TARGETS:
        out[name] = _workers.state(name)
    return out


class GpuBody(BaseModel):
    targets: list[str] | None = None


def _worker_targets(body: GpuBody | None) -> list[str]:
    wanted = (body.targets if body else None) or list(SERVICE_NAMES)
    return [n for n in wanted if n in SERVICE_NAMES]


@app.post("/gpu/unload")
async def gpu_unload(req: Request):
    """只卸模型不撤进程：targets 缺省全部（moss/asr/diarize/embedder），已休眠的 worker 跳过。"""
    try:
        body = await req.json()
    except Exception:
        body = {}
    targets = body.get("targets") or ["moss", "asr", "diarize", "embedder"]
    results = {}
    global _embedder
    for name in targets:
        if name == "embedder":
            _embedder = None
            gc.collect()
            results[name] = {"ok": True}
            continue
        base = GPU_TARGETS.get(name)
        if not base:
            results[name] = {"error": "unknown target"}
            continue
        try:
            if not _workers.awake(name):
                results[name] = {"ok": True, "sleeping": True}
                continue
            r = httpx.post(base + "/unload", timeout=60, trust_env=False)
            results[name] = r.json() if r.status_code == 200 else {"error": "http %d" % r.status_code}
        except Exception as e:
            results[name] = {"error": str(e)[:120]}
    return JSONResponse(results)


@app.post("/gpu/sleep")
def gpu_sleep(body: GpuBody | None = None):
    """让 worker 休眠：停服务，进程与显存全部释放；targets 缺省全部 worker。下次请求自动唤醒。"""
    results = {}
    with _infer_lock:
        for name in _worker_targets(body):
            try:
                results[name] = {"ok": True, "slept": _workers.sleep(name)}
            except Exception as e:
                results[name] = {"error": str(e)[:120]}
    return JSONResponse(results)


if __name__ == "__main__":
    _workers.start()
    uvicorn.run(app, host="0.0.0.0", port=10096)
