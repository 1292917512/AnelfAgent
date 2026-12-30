import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RealtimeVoiceClient } from "./realtime-voice";

const audio = vi.hoisted(() => ({
  start: vi.fn(), stop: vi.fn(), enableMic: vi.fn(), flushMic: vi.fn(),
  interrupt: vi.fn(), finishPlayback: vi.fn(),
}));
vi.mock("./realtime-audio", () => ({
  CAPTURE_RATE: 16000,
  RealtimeAudio: class {
    start = audio.start;
    stop = audio.stop;
    enableMic = audio.enableMic;
    flushMic = audio.flushMic;
    interrupt = audio.interrupt;
    finishPlayback = audio.finishPlayback;
  },
}));

const sockets: Socket[] = [];
class Socket {
  static readonly OPEN = 1;
  readyState = Socket.OPEN;
  bufferedAmount = 0;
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

  receive(message: object) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(message) }));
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

it("clears native captions and releases the microphone only on a terminal error", async () => {
  const onClose = vi.fn();
  const onPartial = vi.fn();
  const client = new RealtimeVoiceClient({ onPartial, onClose });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0]!;
  ws.ack(true);
  await started;
  ws.receive({ type: "rt_partial", role: "assistant", text: "收到" });
  ws.receive({ type: "rt_final", role: "assistant", text: "收到了" });
  expect(onPartial.mock.calls).toEqual([["收到"], [""]]);
  ws.receive({ type: "rt_error", level: "warn", message: "短暂中断" });
  expect(client.isActive).toBe(true);
  ws.receive({ type: "rt_error", closed: true, message: "提供方已结束通话" });
  client.stop();
  expect(client.isActive).toBe(false);
  expect(audio.stop).toHaveBeenCalledOnce();
  expect(onClose).toHaveBeenCalledOnce();
  expect(sockets).toHaveLength(1);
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

it("flushes the last pressed frame before release and orders a quick second press", async () => {
  const client = new RealtimeVoiceClient({}, { callMode: "ptt" });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0];
  const args = audio.start.mock.calls[0];
  if (!ws || !args) throw new Error("Missing connection");
  ws.ack(true);
  await started;
  ws.send.mockClear();
  let release: (() => void) | undefined;
  audio.flushMic.mockReturnValueOnce(new Promise<void>((resolve) => { release = resolve; }));
  client.pttDown();
  client.pttUp();
  client.pttDown();
  const tail = new ArrayBuffer(320);
  args[1]({ frame: tail, level: 0.15 });
  expect(ws.send).toHaveBeenCalledTimes(2);
  release?.();
  await vi.advanceTimersByTimeAsync(0);
  const press = JSON.stringify({ action: "ptt_state", active: true });
  const up = JSON.stringify({ action: "ptt_state", active: false });
  expect(ws.send.mock.calls).toEqual([[press], [tail], [up], [press]]);
  client.stop();
});

it("marks each incomplete press during one long upload backlog", async () => {
  const onError = vi.fn();
  const client = new RealtimeVoiceClient({ onError }, { callMode: "ptt" });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0]!;
  const frame = audio.start.mock.calls[0]![1];
  ws.ack(true);
  await started;
  audio.flushMic.mockResolvedValueOnce(undefined);
  ws.send.mockClear();
  ws.bufferedAmount = 40000;
  client.pttDown();
  frame({ frame: new ArrayBuffer(12), level: 0.3 });
  client.pttUp();
  await vi.advanceTimersByTimeAsync(0);
  ws.bufferedAmount = 13000;
  client.pttDown();
  frame({ frame: new ArrayBuffer(14), level: 0.3 });
  frame({ frame: new ArrayBuffer(16), level: 0.3 });
  expect(ws.send.mock.calls.map(([message]) => JSON.parse(message).action)).toEqual([
    "ptt_state", "voice_gap", "ptt_state", "ptt_state", "voice_gap",
  ]);
  expect(onError).toHaveBeenCalledOnce();
  client.stop();
});

it("requires a fresh PTT press after disconnecting mid-utterance", async () => {
  const client = new RealtimeVoiceClient({}, { callMode: "ptt" });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  sockets[0]!.ack(true);
  await started;
  client.pttDown();
  sockets[0]!.onclose?.();
  client.pttDown();
  await vi.advanceTimersByTimeAsync(400);
  const resumed = sockets[1]!;
  resumed.ack(true);
  await vi.advanceTimersByTimeAsync(0);
  expect(resumed.send).toHaveBeenLastCalledWith(JSON.stringify({ action: "ptt_state", active: false }));
  expect(audio.enableMic).toHaveBeenLastCalledWith(false);
  client.pttDown();
  expect(resumed.send).toHaveBeenLastCalledWith(JSON.stringify({ action: "ptt_state", active: true }));
  client.stop();
});

it("keeps newer captions and reports rendered samples only to the original socket", async () => {
  const onPartial = vi.fn();
  const onFinal = vi.fn();
  const client = new RealtimeVoiceClient({ onPartial, onFinal });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0];
  if (!ws) throw new Error("Missing socket");
  ws.ack(true);
  await started;
  expect(JSON.parse(ws.send.mock.calls[0]?.[0]).playback_ack).toBe(true);
  ws.send.mockClear();
  ws.receive({ type: "rt_partial", turn_id: 2, text: "新" });
  ws.receive({ type: "rt_partial", turn_id: 1, text: "旧" });
  ws.receive({ type: "rt_final", turn_id: 1, text: "旧" });
  expect(onPartial.mock.calls).toEqual([["新"]]);
  expect(onFinal).not.toHaveBeenCalled();
  ws.receive({ type: "audio_done", playback_id: "a", turn_id: 2 });
  expect(ws.send).not.toHaveBeenCalled();
  const finish = audio.finishPlayback.mock.calls[0]?.[0];
  finish(960);
  expect(JSON.parse(ws.send.mock.calls[0]?.[0])).toEqual({
    action: "voice_play_end", turn_id: 2, playback_id: "a", samples: 960,
  });
  client.stop();
  finish(960);
  expect(ws.send).toHaveBeenCalledTimes(2); // 回执和挂断
});

it("bounds microphone backlog, resumes with fresh samples and ends on device loss", async () => {
  const onError = vi.fn();
  const onClose = vi.fn();
  const client = new RealtimeVoiceClient({ onError, onClose });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0];
  const args = audio.start.mock.calls[0];
  if (!ws || !args) throw new Error("Missing connection");
  ws.ack(true);
  await started;
  ws.send.mockClear();
  ws.bufferedAmount = 40000;
  const frame = (size: number) => args[1]({ frame: new ArrayBuffer(size), level: 0.3 });
  frame(12);
  frame(14);
  ws.bufferedAmount = 13000;
  frame(16);
  expect(onError).toHaveBeenCalledOnce();
  expect(ws.send.mock.calls).toEqual([[JSON.stringify({ action: "voice_gap" })]]);
  ws.send.mockClear();
  ws.bufferedAmount = 0;
  frame(18);
  expect(ws.send).toHaveBeenCalledOnce();
  expect(ws.send.mock.calls[0]?.[0].byteLength).toBe(18);
  args[2]();
  await vi.advanceTimersByTimeAsync(5000);
  expect(client.isActive).toBe(false);
  expect(sockets).toHaveLength(1);
  expect(onClose).toHaveBeenCalledOnce();
});

it("accepts only the current desktop operation while retaining late release receipts", async () => {
  const onDesktop = vi.fn();
  const onDesktopTask = vi.fn();
  const onDesktopMode = vi.fn();
  const client = new RealtimeVoiceClient({ onDesktop, onDesktopTask, onDesktopMode }, { callMode: "ptt" });
  const started = client.start();
  await vi.advanceTimersByTimeAsync(0);
  const ws = sockets[0];
  if (!ws) throw new Error("Missing connection");
  ws.ack(true);
  await started;
  ws.send.mockClear();
  client.setDesktopMode(true);
  ws.receive({ type: "rt_desktop_mode", ok: true, enabled: true });
  expect(onDesktopMode).toHaveBeenLastCalledWith(true);
  ws.receive({ type: "rt_desktop_task", state: "accepted", turn_id: 1 });
  expect(onDesktopTask).toHaveBeenLastCalledWith("accepted");
  const current = { type: "rt_desktop", operation_id: "current", turn_id: 1, state: "running", revision: 2 };
  ws.receive(current);
  ws.receive({ ...current, revision: 1, operation_id: "old" });
  client.stopDesktop("old");
  client.stopDesktop("current");
  ws.receive({ type: "rt_final", turn_id: 2, text: "停止" });
  ws.receive({ type: "rt_desktop_task", state: "replied", turn_id: 1 });
  expect(onDesktopTask).toHaveBeenLastCalledWith("accepted");
  ws.receive({ ...current, revision: 3, state: "settled", input_released: true, input_outcome: "partial" });
  client.stopDesktop("current");
  expect(onDesktop).toHaveBeenCalledTimes(2);
  expect(onDesktop).toHaveBeenLastCalledWith(expect.objectContaining({ state: "settled", inputReleased: true, partial: true }));
  expect(ws.send.mock.calls).toEqual([
    [JSON.stringify({ action: "voice_desktop_mode", enabled: true })],
    [JSON.stringify({ action: "voice_desktop_stop", operation_id: "current" })],
  ]);
  client.stop();
  expect(onDesktop).toHaveBeenLastCalledWith();
  expect(onDesktopTask).toHaveBeenLastCalledWith();
  expect(onDesktopMode).toHaveBeenLastCalledWith(false);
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
