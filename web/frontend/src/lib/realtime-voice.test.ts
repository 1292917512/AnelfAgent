import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RealtimeVoiceClient } from "./realtime-voice";

const audio = vi.hoisted(() => ({ start: vi.fn(), stop: vi.fn(), enableMic: vi.fn() }));
vi.mock("./realtime-audio", () => ({
  CAPTURE_RATE: 16000,
  RealtimeAudio: class {
    start = audio.start;
    stop = audio.stop;
    enableMic = audio.enableMic;
  },
}));

const sockets: Socket[] = [];
class Socket {
  static readonly OPEN = 1;
  readyState = Socket.OPEN;
  onopen?: () => void;
  onclose?: () => void;
  onmessage?: (event: MessageEvent<string>) => void;
  send = vi.fn();
  close = vi.fn(() => { this.onclose?.(); });

  constructor() {
    sockets.push(this);
    void Promise.resolve().then(() => this.onopen?.());
  }

  ack(active: boolean) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "voice_ack", active }) }));
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", Socket);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  vi.useRealTimers();
  sockets.length = 0;
});

it.each(["reject", "timeout", "close"])("releases input without reconnecting after initial %s", async (scenario) => {
  const client = new RealtimeVoiceClient({});
  const result = expect(client.start()).rejects.toThrow();
  await vi.advanceTimersByTimeAsync(0);
  if (scenario === "reject") sockets[0]?.ack(false);
  if (scenario === "close") sockets[0]?.onclose?.();
  await vi.advanceTimersByTimeAsync(10000);
  await result;
  expect(sockets).toHaveLength(1);
  expect(audio.stop).toHaveBeenCalledOnce();
  expect(client.isActive).toBe(false);
});

it("cancels a pending acknowledgement and releases the server session", async () => {
  const client = new RealtimeVoiceClient({});
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  client.stop();
  await started;
  expect(sockets[0]?.send).toHaveBeenLastCalledWith(JSON.stringify({ action: "voice_end" }));
  expect(sockets[0]?.close).toHaveBeenCalledOnce();
  expect(audio.stop).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

it("limits retries to three per disconnect and releases a muted microphone on exhaustion", async () => {
  const onClose = vi.fn();
  const client = new RealtimeVoiceClient({ onClose });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  sockets[0]?.ack(true);
  await started;
  sockets[0]?.onclose?.();
  expect(audio.enableMic).toHaveBeenLastCalledWith(false);
  for (const attempt of [1, 2, 3]) {
    await vi.advanceTimersByTimeAsync(400 * attempt);
    expect(sockets).toHaveLength(attempt + 1);
    sockets[attempt]?.onclose?.();
  }
  await vi.advanceTimersByTimeAsync(15000);
  expect(sockets).toHaveLength(4);
  expect(onClose).toHaveBeenCalledOnce();
  expect(audio.start).toHaveBeenCalledOnce();
  expect(audio.stop).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});
