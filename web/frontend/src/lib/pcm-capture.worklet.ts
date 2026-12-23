/** 在音频线程拼接 60ms PCM16 上行帧，跨线程直接转移帧缓冲。 */
declare const sampleRate: number;
declare class AudioWorkletProcessor {
  readonly port: MessagePort;
}
declare function registerProcessor(name: string, processor: typeof PcmCapture): void;

function startFrame(rate: number, samplesPerFrame: number): DataView {
  const view = new DataView(new ArrayBuffer(8 + samplesPerFrame * 2));
  view.setUint32(0, 0x4e454b4f); // NEKO
  view.setUint32(4, rate, true);
  return view;
}

class PcmCapture extends AudioWorkletProcessor {
  private readonly rate: number;
  private readonly samplesPerFrame: number;
  private frame: DataView;
  private count = 0;
  private power = 0;
  private weight = 0;
  private sum = 0;
  private enabled = false;
  private generation = 0;

  constructor(options: { processorOptions: { targetRate: number } }) {
    super();
    this.rate = options.processorOptions.targetRate;
    if (!Number.isInteger(this.rate) || this.rate < 8000 || this.rate > 48000) throw new RangeError("Invalid PCM rate");
    this.samplesPerFrame = Math.round(this.rate * 0.06);
    this.frame = startFrame(this.rate, this.samplesPerFrame);
    this.port.onmessage = ({ data }: MessageEvent<{ flush: number } | { enabled: boolean; generation: number }>) => {
      if ("flush" in data) {
        if (data.flush !== this.generation) return;
        this.enabled = false;
        if (this.count) this.sendFrame();
        this.port.postMessage({ flushed: this.generation });
        return;
      }
      this.enabled = data.enabled;
      this.generation = data.generation;
      this.weight = this.sum = this.count = this.power = 0;
    };
  }

  private sendFrame(): void {
    const frame = this.count === this.samplesPerFrame ? this.frame.buffer : this.frame.buffer.slice(0, 8 + this.count * 2);
    const level = Math.min(1, Math.sqrt(this.power / this.count) * 4);
    this.port.postMessage({ frame, level, generation: this.generation }, [frame]);
    this.frame = startFrame(this.rate, this.samplesPerFrame);
    this.count = this.power = 0;
  }

  private append(sample: number): void {
    const value = Math.max(-1, Math.min(1, sample));
    this.frame.setInt16(8 + 2 * this.count, value < 0 ? value * 32768 : value * 32767, true);
    this.power += value * value;
    if (++this.count === this.samplesPerFrame) this.sendFrame();
  }

  process(inputs: Float32Array[][]): boolean {
    if (!this.enabled) return true;
    const samples = inputs[0]?.[0];
    if (!samples) return true;
    if (sampleRate === this.rate) {
      for (const sample of samples) this.append(sample);
      return true;
    }
    // 只在浏览器无法原生输出目标频率时启用。按两个采样区间的重叠时间加权，
    // 用整数累计跨音频块的余量，避免 44.1kHz 等非整倍频率随通话时长漂移。
    for (const sample of samples) {
      let remaining = this.rate;
      while (remaining > 0) {
        const overlap = Math.min(remaining, sampleRate - this.weight);
        this.sum += sample * overlap;
        this.weight += overlap;
        remaining -= overlap;
        if (this.weight === sampleRate) {
          this.append(this.sum / sampleRate);
          this.sum = 0;
          this.weight = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCapture);
export {};
