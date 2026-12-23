import type { CaptureSource } from "./types";
import captureModule from "./pcm-capture.worklet.ts?worker&url";

export const CAPTURE_RATE = 16000;
export interface CaptureFrame { frame: ArrayBuffer; level: number }
interface CaptureOptions {
  source?: CaptureSource;
  mode?: "call" | "clip";
  onEnded?: () => void;
}

const DEVICE_KEY = "anelf_input_device";

export function preferredMicrophone(): string {
  try { return sessionStorage.getItem(DEVICE_KEY) ?? ""; }
  catch { return ""; }
}

export function selectMicrophone(id: string) {
  if (id) sessionStorage.setItem(DEVICE_KEY, id);
  else sessionStorage.removeItem(DEVICE_KEY);
}

async function requestAudio({ source, mode }: CaptureOptions): Promise<MediaStream> {
  if (source === "shared") {
    if (!navigator.mediaDevices?.getDisplayMedia) throw new DOMException("Display audio", "NotSupportedError");
    // 浏览器要求同时请求视频。授权后立即释放视频，不连接、读取或上传图像。
    const stream = await navigator.mediaDevices.getDisplayMedia({ audio: true, video: { frameRate: 1 } });
    stream.getVideoTracks().forEach((track) => track.stop());
    return stream;
  }
  if (!navigator.mediaDevices?.getUserMedia) throw new DOMException("Microphone", "NotSupportedError");
  const id = preferredMicrophone();
  // 通话回声参考来自浏览器的播放设备。级联链已有可配置的降噪和增益，避免重复处理。
  const processing = { echoCancellation: mode !== "clip", noiseSuppression: false, autoGainControl: false };
  return navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, ...processing, ...(id && { deviceId: { exact: id } }) },
  });
}

/** 一个授权流对应一个采集链。重新启用时丢弃上次未完成的帧。 */
export class AudioInput {
  private stream?: MediaStream;
  private context?: AudioContext;
  private node?: AudioWorkletNode;
  private signal?: AbortSignal;
  private enabled = false;
  private generation = 0;
  private flushed?: () => void;

  private connect(stream: MediaStream, rate?: number) {
    const context = rate ? new AudioContext({ sampleRate: rate }) : new AudioContext();
    this.context = context;
    return { context, input: context.createMediaStreamSource(stream) };
  }

  private openContext(stream: MediaStream) {
    try {
      return this.connect(stream, CAPTURE_RATE);
    } catch (error) {
      if (!(error instanceof DOMException) || error.name !== "NotSupportedError") throw error;
      // 部分浏览器在创建上下文或连接设备时拒绝指定采样率。复用同一个授权流。
      void this.context?.close().catch(() => undefined);
      this.context = undefined;
      return this.connect(stream);
    }
  }

  private async resume(context: AudioContext, signal: AbortSignal) {
    if (context.state !== "suspended") return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cancel: (() => void) | undefined;
    try {
      await Promise.race([
        context.resume(),
        new Promise<void>((resolve, reject) => {
          cancel = resolve;
          signal.addEventListener("abort", cancel, { once: true });
          timer = setTimeout(() => reject(new DOMException("Audio is suspended", "NotAllowedError")), 5000);
        }),
      ]);
    } finally {
      clearTimeout(timer);
      if (cancel) signal.removeEventListener("abort", cancel);
    }
  }

  async start(signal: AbortSignal, receive: (frame: CaptureFrame) => void, options: CaptureOptions = {}): Promise<void> {
    if (signal.aborted) return;
    if (this.signal) throw new DOMException("Capture already active", "InvalidStateError");
    this.signal = signal;
    signal.addEventListener("abort", this.stop, { once: true });
    const ended = () => {
      if (this.signal !== signal) return;
      this.stop();
      options.onEnded?.();
    };
    try {
      const stream = await requestAudio(options);
      if (this.signal !== signal) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      this.stream = stream;
      const track = stream.getAudioTracks()[0];
      if (!track || track.readyState === "ended") throw new DOMException("No audio track", "NotFoundError");
      track.onended = ended;
      stream.getAudioTracks().forEach((t) => { t.enabled = false; });
      const { context, input } = this.openContext(stream);
      await this.resume(context, signal);
      if (this.signal !== signal) return;
      if (!context.audioWorklet) throw new DOMException("AudioWorklet unavailable", "NotSupportedError");
      await context.audioWorklet.addModule(captureModule);
      if (this.signal !== signal) return;
      const node = new AudioWorkletNode(context, "pcm-capture", {
        channelCount: 1, channelCountMode: "explicit", channelInterpretation: "speakers",
        processorOptions: { targetRate: CAPTURE_RATE },
      });
      this.node = node;
      node.onprocessorerror = ended;
      node.port.onmessage = ({ data }: MessageEvent<CaptureFrame & { generation: number } | { flushed: number }>) => {
        if ("flushed" in data) {
          if (this.generation === data.flushed) this.flushed?.();
        } else if (this.enabled && this.generation === data.generation) receive(data);
      };
      input.connect(node);
      node.connect(context.destination);
    } catch (error) {
      if (this.signal === signal) this.stop();
      throw error;
    }
  }

  enable(enabled: boolean): void {
    if (!this.node || enabled === this.enabled) return;
    this.flushed?.();
    this.enabled = enabled;
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = enabled; });
    this.node.port.postMessage({ enabled, generation: ++this.generation });
  }

  /** 立即关麦，只接收音频线程已经采到的尾音。挂断或换代可取消等待。 */
  async flush(): Promise<void> {
    const node = this.node;
    if (!node || !this.enabled) return;
    const generation = this.generation;
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = false; });
    await new Promise<void>((resolve) => {
      const done = () => {
        clearTimeout(timer);
        if (this.flushed === done) this.flushed = undefined;
        resolve();
      };
      const timer = setTimeout(done, 250);
      this.flushed = done;
      try { node.port.postMessage({ flush: generation }); }
      catch { done(); }
    });
    if (this.node === node && this.generation === generation) this.enable(false);
  }

  async finish(): Promise<void> {
    const node = this.node;
    await this.flush();
    if (this.node === node) this.stop();
  }

  stop = (): void => {
    this.signal?.removeEventListener("abort", this.stop);
    this.signal = undefined;
    this.flushed?.();
    this.flushed = undefined;
    this.enabled = false;
    if (this.node) {
      this.node.onprocessorerror = null;
      this.node.port.onmessage = null;
      this.node.port.close();
      this.node.disconnect();
      this.node = undefined;
    }
    this.stream?.getTracks().forEach((track) => {
      track.onended = null;
      if (track.readyState !== "ended") track.stop();
    });
    this.stream = undefined;
    void this.context?.close().catch(() => undefined);
    this.context = undefined;
  };
}
