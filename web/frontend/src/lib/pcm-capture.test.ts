import { afterEach, expect, it, vi } from "vitest";
import { AudioInput } from "./audio-input";
import { CAPTURE_RATE, RealtimeAudio, type CaptureFrame } from "./realtime-audio";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it.each([16000, 44100, 48000])("converts %i Hz blocks to exact 60 ms voice frames without drift", async (rate) => {
  const frames: (CaptureFrame & { generation: number })[] = [];
  type Processor = { process(inputs: Float32Array[][]): boolean; port: { onmessage: (event: { data: unknown }) => void } };
  let flushed = false;
  let processor: Processor | undefined;
  vi.stubGlobal("sampleRate", rate);
  vi.stubGlobal("AudioWorkletProcessor", class {
    port = { postMessage: (data: typeof frames[number] | { flushed: number }) => {
      if ("flushed" in data) flushed = data.flushed === 3;
      else frames.push(data);
    } };
  });
  vi.stubGlobal("registerProcessor", (name: string, Ctor: new (options: AudioWorkletNodeOptions) => Processor) => {
    expect(name).toBe("pcm-capture");
    processor = new Ctor({ processorOptions: { targetRate: CAPTURE_RATE } });
  });
  await import("./pcm-capture.worklet");
  if (!processor) throw new Error("missing processor");
  const input = new Float32Array(rate * 3).fill(0.125);
  processor.process([[input]]);
  expect(frames).toHaveLength(0);
  processor.port.onmessage({ data: { enabled: true, generation: 1 } });
  for (let i = 0; i < input.length; i += 128) processor.process([[input.subarray(i, i + 128)]]);
  expect(frames).toHaveLength(50);
  for (const { frame, level } of frames) {
    const view = new DataView(frame);
    expect(view.getUint32(0)).toBe(0x4e454b4f);
    expect(view.getUint32(4, true)).toBe(CAPTURE_RATE);
    expect(view.byteLength).toBe(1928);
    expect(view.getInt16(8, true)).toBe(4095);
    expect(level).toBeCloseTo(0.5);
  }
  processor.process([[input.subarray(0, rate / 100)]]);
  processor.port.onmessage({ data: { enabled: false, generation: 2 } });
  processor.process([[input]]);
  processor.port.onmessage({ data: { enabled: true, generation: 3 } });
  processor.process([[new Float32Array(rate / 50).fill(-0.5)]]);
  processor.port.onmessage({ data: { flush: 1 } });
  expect(flushed).toBe(false);
  processor.port.onmessage({ data: { flush: 3 } });
  processor.process([[input]]);
  expect(flushed).toBe(true);
  expect(frames).toHaveLength(51);
  const tail = frames[50];
  if (!tail) throw new Error("missing partial frame");
  expect(tail.generation).toBe(3);
  expect(tail.frame.byteLength).toBe(8 + 2 * 320);
  expect(new DataView(tail.frame).getInt16(8, true)).toBe(-16384);
});

it.each(["constructor", "input"])("falls back to the device rate at %s and releases the mic", async (failure) => {
  const track = { enabled: true, stop: vi.fn(), onended: null as (() => void) | null };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  const options: (AudioContextOptions | undefined)[] = [];
  const close = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: async () => stream } });
  vi.stubGlobal("AudioContext", class {
    readonly exact: boolean;
    constructor(opt?: AudioContextOptions) {
      options.push(opt);
      this.exact = !!opt?.sampleRate;
      if (this.exact && failure === "constructor") throw new DOMException("device rate", "NotSupportedError");
    }
    close = close;
    audioWorklet = { addModule: vi.fn() };
    createMediaStreamSource = () => {
      if (this.exact) throw new DOMException("device rate", "NotSupportedError");
      return { connect: vi.fn() };
    };
  });
  vi.stubGlobal("AudioWorkletNode", class {
    port = { close: vi.fn(), postMessage: vi.fn() };
    connect = vi.fn();
    disconnect = vi.fn();
    constructor(_ctx: AudioContext, _name: string, options: AudioWorkletNodeOptions) {
      expect(options.channelCountMode).toBe("explicit");
      expect(options.processorOptions?.targetRate).toBe(16000);
    }
  });
  const audio = new RealtimeAudio();
  const ended = vi.fn();
  await audio.start(new AbortController().signal, vi.fn(), ended);
  expect(options).toEqual([{ sampleRate: 16000 }, undefined]);
  expect(track.enabled).toBe(false);
  audio.enableMic(true);
  expect(track.enabled).toBe(true);
  track.onended?.();
  expect(ended).toHaveBeenCalledOnce();
  audio.stop();
  expect(close).toHaveBeenCalledTimes(failure === "input" ? 2 : 1);
  expect(track.stop).toHaveBeenCalledOnce();
});

it("releases a late permission grant and keeps the explicitly selected microphone", async () => {
  const track = { stop: vi.fn() };
  const getUserMedia = vi.fn().mockResolvedValue({ getTracks: () => [track] });
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  vi.stubGlobal("sessionStorage", { getItem: () => "external-input" });
  const cancel = new AbortController();
  const pending = new AudioInput().start(cancel.signal, vi.fn());
  cancel.abort();
  await pending;
  expect(getUserMedia).toHaveBeenCalledWith(expect.objectContaining({ audio: expect.objectContaining({
    deviceId: { exact: "external-input" }, echoCancellation: true, noiseSuppression: false, autoGainControl: false,
  }) }));
  expect(track.stop).toHaveBeenCalledOnce();
});

it("closes video immediately and never requests a microphone for a silent share", async () => {
  const video = { stop: vi.fn(), readyState: "live" };
  video.stop.mockImplementation(() => { video.readyState = "ended"; });
  const getUserMedia = vi.fn();
  const getDisplayMedia = vi.fn().mockResolvedValue({
    getTracks: () => [video], getAudioTracks: () => [], getVideoTracks: () => [video],
  });
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia, getDisplayMedia } });
  await expect(new AudioInput().start(new AbortController().signal, vi.fn(), { source: "shared" }))
    .rejects.toMatchObject({ name: "NotFoundError" });
  expect(video.stop).toHaveBeenCalledOnce();
  expect(getUserMedia).not.toHaveBeenCalled();
});
