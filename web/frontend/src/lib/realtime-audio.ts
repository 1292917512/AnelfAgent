import captureModule from "./pcm-capture.worklet.ts?worker&url";

export const CAPTURE_RATE = 16000;
export interface CaptureFrame { frame: ArrayBuffer; level: number }

/** 一次通话持有一个采集链和一个播放时钟，重连期间静音并复用设备。 */
export class RealtimeAudio {
  private stream?: MediaStream;
  private capture?: AudioContext;
  private node?: AudioWorkletNode;
  private playback?: AudioContext;
  private gain?: GainNode;
  private playTime = 0;
  private volume = 1;

  async start(signal: AbortSignal, receive: (frame: CaptureFrame) => void): Promise<void> {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (signal.aborted) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    this.stream = stream;
    this.enableMic(false);
    const context = new AudioContext({ sampleRate: CAPTURE_RATE });
    this.capture = context;
    await context.audioWorklet.addModule(captureModule);
    if (signal.aborted) return;
    const node = new AudioWorkletNode(context, "pcm-capture");
    this.node = node;
    node.port.onmessage = (event: MessageEvent<CaptureFrame>) => receive(event.data);
    context.createMediaStreamSource(stream).connect(node);
    node.connect(context.destination);
  }

  enableMic(enabled: boolean): void {
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = enabled; });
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
      this.playback = new AudioContext({ sampleRate: rate });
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
    if (this.node) {
      this.node.port.onmessage = null;
      this.node.port.close();
      this.node.disconnect();
      this.node = undefined;
    }
    this.stream?.getTracks().forEach((track) => track.stop());
    this.stream = undefined;
    void this.capture?.close().catch(() => undefined);
    this.capture = undefined;
    this.interrupt();
  }
}
