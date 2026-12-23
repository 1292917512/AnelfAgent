import { useEffect, useRef, useState } from "react";
import { AudioInput, CAPTURE_RATE } from "@/lib/audio-input";
import type { CaptureSource } from "@/lib/types";

interface Clip {
  source: CaptureSource;
  startedMs: number;
  frames: ArrayBuffer[];
  samples: number;
}

interface Session extends Clip {
  abort: AbortController;
  input: AudioInput;
  finishing: boolean;
  timeout?: ReturnType<typeof setTimeout>;
}

function release(session: Session | null) {
  if (!session) return;
  clearTimeout(session.timeout);
  session.abort.abort();
}

/** 只在用户确认提交后才将录音交给服务器。丢弃、切页和迟到的设备授权都要释放。 */
export function useAudioCapture(maxMs: number) {
  const live = useRef<Session | null>(null);
  const [phase, setPhase] = useState<"idle" | "asking" | "listening" | "stopping" | "ready">("idle");
  const [source, setSource] = useState<CaptureSource>("microphone");
  const [level, setLevel] = useState(0);
  const [duration, setDuration] = useState(0);
  const [error, setError] = useState("");
  const [clip, setClip] = useState<Clip>();
  const maxSamples = Math.floor(maxMs * CAPTURE_RATE / 1000);

  useEffect(() => () => {
    release(live.current);
    live.current = null;
  }, []);

  function discard() {
    release(live.current);
    live.current = null;
    setPhase("idle");
    setClip(undefined);
    setError("");
    setLevel(0);
    setDuration(0);
  }

  async function finish() {
    const session = live.current;
    if (!session || session.finishing) return;
    session.finishing = true;
    setPhase("stopping");
    try {
      await session.input.finish();
    } finally {
      if (live.current === session) {
        const { frames, startedMs, samples, source } = session;
        discard();
        if (samples * 1000 < CAPTURE_RATE * 180) {
          setError("tooShort");
        } else {
          setDuration(samples * 1000 / CAPTURE_RATE);
          setClip({ frames, startedMs, samples, source });
          setPhase("ready");
        }
      }
    }
  }

  async function begin(next: CaptureSource) {
    if (live.current || clip) return;
    const session: Session = {
      source: next, startedMs: 0, samples: 0, frames: [], finishing: false,
      abort: new AbortController(), input: new AudioInput(),
    };
    live.current = session;
    setSource(next);
    setError("");
    setPhase("asking");
    try {
      await session.input.start(session.abort.signal, ({ frame, level }) => {
        if (session !== live.current || session.samples >= maxSamples) return;
        const count = Math.min((frame.byteLength - 8) / 2, maxSamples - session.samples);
        session.frames.push(count * 2 + 8 < frame.byteLength ? frame.slice(0, count * 2 + 8) : frame);
        session.samples += count;
        setDuration(1000 * session.samples / CAPTURE_RATE);
        setLevel(level);
        if (session.samples >= maxSamples) void finish();
      }, { source: next, mode: "clip", onEnded: () => void finish() });
      if (session !== live.current || session.finishing) return;
      session.startedMs = Date.now();
      session.timeout = setTimeout(() => void finish(), maxMs);
      session.input.enable(true);
      setPhase("listening");
    } catch (err) {
      if (live.current !== session) return;
      discard();
      const name = err instanceof Error ? err.name : "";
      if (name === "NotAllowedError" || name === "AbortError") setError("denied");
      else if (name === "NotSupportedError") setError("unsupported");
      else if (name === "NotFoundError" && next === "shared") setError("noSharedAudio");
      else setError(next === "shared" ? "shareFailed" : "micFailed");
    }
  }

  return { phase, source, level, duration, clip, begin, finish, discard, error };
}

/** 先在浏览器本地试听。帧头仅用于传输，WAV 数据段保存原采样。 */
export function previewWav(clip: Clip): Blob {
  const header = new DataView(new ArrayBuffer(44));
  const bytes = clip.samples * 2;
  header.setUint32(0, 0x52494646); // RIFF
  header.setUint32(4, 36 + bytes, true);
  header.setUint32(8, 0x57415645); // WAVE
  header.setUint32(12, 0x666d7420); // fmt
  header.setUint32(16, 16, true);
  header.setUint16(20, 1, true);
  header.setUint16(22, 1, true);
  header.setUint32(24, CAPTURE_RATE, true);
  header.setUint32(28, CAPTURE_RATE * 2, true);
  header.setUint16(32, 2, true);
  header.setUint16(34, 16, true);
  header.setUint32(36, 0x64617461); // data
  header.setUint32(40, bytes, true);
  return new Blob([header, ...clip.frames.map((frame) => new Uint8Array(frame, 8))], { type: "audio/wav" });
}
