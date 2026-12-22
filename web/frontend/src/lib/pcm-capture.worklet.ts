/** 在音频线程拼接 60ms PCM16 上行帧，跨线程直接转移帧缓冲。 */
declare const sampleRate: number;
declare class AudioWorkletProcessor {
  readonly port: MessagePort;
}
declare function registerProcessor(name: string, processor: typeof PcmCapture): void;

const samplesPerFrame = Math.floor(sampleRate * 0.06);

function startFrame(): DataView {
  const view = new DataView(new ArrayBuffer(8 + samplesPerFrame * 2));
  view.setUint32(0, 0x4e454b4f); // NEKO
  view.setUint32(4, sampleRate, true);
  return view;
}

class PcmCapture extends AudioWorkletProcessor {
  private frame = startFrame();
  private count = 0;
  private power = 0;

  process(inputs: Float32Array[][]): boolean {
    const samples = inputs[0]?.[0];
    if (!samples) return true;
    for (const sample of samples) {
      const value = Math.max(-1, Math.min(1, sample));
      this.frame.setInt16(8 + 2 * this.count, value < 0 ? value * 32768 : value * 32767, true);
      this.power += value * value;
      if (++this.count === samplesPerFrame) {
        const frame = this.frame.buffer;
        const level = Math.min(1, Math.sqrt(this.power / samplesPerFrame) * 4);
        this.port.postMessage({ frame, level }, [frame]);
        this.frame = startFrame();
        this.count = 0;
        this.power = 0;
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCapture);
export {};
