import { afterEach, expect, it, vi } from "vitest";
import { RealtimeAudio } from "./realtime-audio";

afterEach(() => vi.unstubAllGlobals());

function pcm(size: number) {
  const data = new DataView(new ArrayBuffer(8 + 2 * size));
  data.setUint32(0, 0x4e454b4f);
  data.setUint32(4, 48000, true);
  return data.buffer;
}

it("confirms the completed audio group once and suppresses stopped sources", () => {
  const sources: { onended?: () => void }[] = [];
  vi.stubGlobal("AudioContext", class {
    currentTime = 0;
    createGain = () => ({ gain: {}, connect: vi.fn() });
    createBuffer = (_: number, size: number) => ({
      length: size, duration: size / 48000, getChannelData: () => new Float32Array(size),
    });
    createBufferSource() {
      const source = { onended: undefined, start: vi.fn(), connect: vi.fn(), stop: vi.fn(), disconnect: vi.fn() };
      sources.push(source);
      return source;
    }
    close = vi.fn().mockResolvedValue(undefined);
  });
  const audio = new RealtimeAudio();
  const done = vi.fn();
  audio.play(pcm(960));
  audio.play(pcm(480));
  audio.finishPlayback(done);
  sources[0]?.onended?.();
  expect(done).not.toHaveBeenCalled();
  sources[1]?.onended?.();
  sources[1]?.onended?.();
  expect(done.mock.calls).toEqual([[1440]]);

  audio.play(pcm(222));
  sources[2]?.onended?.();
  audio.finishPlayback(done);
  expect(done.mock.calls).toEqual([[1440], [222]]);

  audio.play(pcm(333));
  audio.finishPlayback(done);
  const staleEnd = sources[3]?.onended;
  audio.interrupt();
  staleEnd?.();
  expect(done).toHaveBeenCalledTimes(2);
  audio.stop();
});
