import { AudioInput, type CaptureFrame } from "./audio-input";

export { CAPTURE_RATE, type CaptureFrame } from "./audio-input";

type PlaybackGroup = { pending: number; samples: number; done?: (samples: number) => void };

/** 一次通话持有一个采集链和一个播放时钟，重连期间静音并复用设备。 */
export class RealtimeAudio {
  private readonly input = new AudioInput();
  private playback?: AudioContext;
  private gain?: GainNode;
  private playTime = 0;
  private volume = 1;
  private readonly sources = new Set<AudioBufferSourceNode>();
  private group: PlaybackGroup = { pending: 0, samples: 0 };

  start(signal: AbortSignal, receive: (frame: CaptureFrame) => void, onEnded?: () => void): Promise<void> {
    return this.input.start(signal, receive, { onEnded });
  }

  enableMic(enabled: boolean): void {
    this.input.enable(enabled);
  }

  flushMic(): Promise<void> {
    return this.input.flush();
  }

  setVolume(volume: number): void {
    this.volume = Math.max(0, Math.min(1, volume));
    if (this.gain) this.gain.gain.value = this.volume;
  }

  play(frame: ArrayBuffer): void {
    if (frame.byteLength < 10 || frame.byteLength % 2) return;
    const view = new DataView(frame);
    const rate = view.getUint32(4, true);
    if (view.getUint32(0) !== 0x4e454b4f || ![16000, 24000, 48000].includes(rate)) return;
    if (!this.playback) {
      // AudioBuffer 自带采样率，由浏览器转换到输出设备的实际频率。
      this.playback = new AudioContext();
      this.gain = this.playback.createGain();
      this.gain.gain.value = this.volume;
      this.gain.connect(this.playback.destination);
    }
    const context = this.playback;
    if (context.state === "suspended") void context.resume().catch(() => undefined);
    const buffer = context.createBuffer(1, (frame.byteLength - 8) / 2, rate);
    const samples = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(8 + 2 * i, true) / 32768;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain ?? context.destination);
    this.playTime = Math.max(this.playTime, context.currentTime + 0.04);
    const group = this.group;
    source.onended = () => {
      if (!this.sources.delete(source)) return;
      source.disconnect();
      group.samples += buffer.length;
      if (--group.pending === 0) group.done?.(group.samples);
    };
    source.start(this.playTime);
    this.sources.add(source);
    group.pending++;
    this.playTime += buffer.duration;
  }

  /** 服务端收束标记只封住本段。最后一个音源自然结束才确认播放。 */
  finishPlayback(done: (samples: number) => void): void {
    const group = this.group;
    this.group = { pending: 0, samples: 0 };
    if (group.pending) group.done = done;
    else done(group.samples);
  }

  interrupt(): void {
    for (const source of this.sources) {
      source.onended = null;
      source.stop();
      source.disconnect();
    }
    this.sources.clear();
    this.group = { pending: 0, samples: 0 };
    this.playTime = 0;
  }

  stop(): void {
    this.input.stop();
    this.interrupt();
    void this.playback?.close().catch(() => undefined);
    this.playback = undefined;
    this.gain = undefined;
  }
}
