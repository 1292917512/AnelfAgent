import { AudioInput, type CaptureFrame } from "./audio-input";

export { CAPTURE_RATE, type CaptureFrame } from "./audio-input";

/** 一次通话持有一个采集链和一个播放时钟，重连期间静音并复用设备。 */
export class RealtimeAudio {
  private readonly input = new AudioInput();
  private playback?: AudioContext;
  private gain?: GainNode;
  private playTime = 0;
  private volume = 1;

  start(signal: AbortSignal, receive: (frame: CaptureFrame) => void, onEnded?: () => void): Promise<void> {
    return this.input.start(signal, receive, { onEnded });
  }

  enableMic(enabled: boolean): void {
    this.input.enable(enabled);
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
    const buffer = context.createBuffer(1, (frame.byteLength - 8) / 2, rate);
    const samples = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(8 + 2 * i, true) / 32768;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain ?? context.destination);
    this.playTime = Math.max(this.playTime, context.currentTime + 0.04);
    source.start(this.playTime);
    this.playTime += buffer.duration;
  }

  interrupt(): void {
    void this.playback?.close().catch(() => undefined);
    this.playback = undefined;
    this.gain = undefined;
    this.playTime = 0;
  }

  stop(): void {
    this.input.stop();
    this.interrupt();
  }
}
