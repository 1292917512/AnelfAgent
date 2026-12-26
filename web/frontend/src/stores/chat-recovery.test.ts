import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AxiosHeaders, type AxiosResponse } from "axios";
import { chatApi } from "@/lib/api";
import { useChatStore } from "./chat-store";
import { emptyBucket } from "./chat-shared";
import type { ActivityRun } from "@/lib/types/activity";
import { useActivityStore } from "./activity-store";
import { useDelegationStore } from "./delegation-store";

class Source extends EventTarget {
  static CLOSED = 2;
  readyState = 1;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();
}
const sources: Source[] = [];
const response = <T,>(data: T): AxiosResponse<T> => ({ data, status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } });

function completedRun(chatId: string, started = 1): ActivityRun {
  return { id: chatId, kind: "conversation", scope: "", origin_scope: "", owner_id: "", actor: "", label: "", input: "", parent_id: "",
    source: { channel: "webui", kind: "user", target: "web_user", session: chatId, scope: "" }, status: "completed", can_stop: false,
    started_at: started, updated_at: 4, ended_at: 4, revision: 1, entry_count: 0, entries: [], truncated: false };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  sources.length = 0;
  vi.stubGlobal("EventSource", class extends Source { constructor() { super(); sources.push(this); } });
  vi.spyOn(chatApi, "history").mockResolvedValue(response([]));
  vi.spyOn(chatApi, "folds").mockResolvedValue(response({ folds: [] }));
  vi.spyOn(chatApi, "delegations").mockResolvedValue(response({ running: [] }));
  vi.spyOn(chatApi, "send").mockResolvedValue(response({ status: "queued" as const, row_id: null, turn_id: "" }));
  vi.spyOn(chatApi, "receipt").mockResolvedValue(response({ status: "accepted" as const, row_id: 70, turn_id: "" }));
  vi.spyOn(useActivityStore.getState(), "load").mockResolvedValue();
  vi.spyOn(useActivityStore.getState(), "reconcile").mockImplementation(() => useActivityStore.getState().load());
  useActivityStore.setState({ runs: [], error: null });
  useDelegationStore.setState({ delegations: {} });
  useChatStore.setState({ activeChatId: "A", buckets: { A: emptyBucket(), B: emptyBucket() } });
});
afterEach(() => {
  useChatStore.getState().stopSSE();
  vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks();
});

it("bounds inactive history caches while keeping drafts, attachments and running conversations", async () => {
  const store = useChatStore.getState();
  const message = { role: "user", content: "Awaiting acknowledgement", cid: "pending", delivery: "unknown" as const };
  const file = { file: new File(["draft"], "draft.txt"), type: "file", uploading: false };
  const historyMessages = Array.from({ length: 180 }, (_, i) => ({ id: i + 1, role: "assistant", content: `History ${i}` }));
  useChatStore.setState({ activeChatId: "A", buckets: {
    A: { ...emptyBucket(), historyLoaded: true, historyExpanded: true, messages: [...historyMessages, message], inputDraft: "Keep draft", pendingFiles: [file] },
    B: emptyBucket(), C: emptyBucket(), D: emptyBucket(),
    running: { ...emptyBucket(), historyLoaded: true, sending: true, messages: [message] },
  } });
  store.setActiveChat("B"); await store.loadHistory("B");
  expect(useChatStore.getState().buckets.A?.messages).toHaveLength(41);
  store.setActiveChat("C"); await store.loadHistory("C");
  store.setActiveChat("D"); await store.loadHistory("D");
  expect(useChatStore.getState().buckets.A).toMatchObject({ messages: [message], historyLoaded: false, inputDraft: "Keep draft", pendingFiles: [file] });
  expect(useChatStore.getState().buckets.running?.messages).toEqual([message]);
  vi.mocked(chatApi.history).mockResolvedValueOnce(response(historyMessages.slice(-40)));
  store.setActiveChat("A"); await store.loadHistory("A");
  expect(useChatStore.getState().buckets.A?.messages).toHaveLength(41);
});

it("rebuilds a closed stream, recovers replies in every waiting chat and preserves drafts", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  await store.send("Question A", "User");
  useChatStore.setState({ activeChatId: "B" });
  await store.send("Question B", "User");
  store.setInputDraft("B", "Unsent draft");
  const buckets = useChatStore.getState().buckets;
  vi.mocked(useActivityStore.getState().load).mockImplementation(async () => { useActivityStore.setState({ runs: [completedRun("A"), completedRun("B")] }); });
  vi.mocked(chatApi.history).mockImplementation(async (_user, _limit, id) => response([
    { id: 1, cid: buckets[id ?? "A"]?.messages[0]?.cid, role: "user", content: `Question ${id}`, ts: 1 },
    { id: 2, role: "assistant", content: `Recovered ${id}`, ts: 2 },
  ]));
  sources[0]!.readyState = Source.CLOSED;
  sources[0]?.onerror?.();
  expect(useChatStore.getState().streamStatus).not.toBe("connected");
  await vi.advanceTimersByTimeAsync(5000);
  expect(sources).toHaveLength(2);
  sources[1]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  for (const id of ["A", "B"]) {
    expect(useChatStore.getState().buckets[id]?.messages.map((message) => message.content)).toContain(`Recovered ${id}`);
    expect(useChatStore.getState().buckets[id]?.sending).toBe(false);
  }
  expect(useChatStore.getState().buckets.B?.inputDraft).toBe("Unsent draft");
  sources[1]!.readyState = Source.CLOSED;
  sources[1]?.onerror?.();
  store.stopSSE();
  await vi.advanceTimersByTimeAsync(60000);
  expect(sources).toHaveLength(2);
});

it("does not declare a reply failed while disconnected or while execution is still running", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  await store.send("Long request", "User");
  sources[0]!.readyState = 0;
  sources[0]?.onerror?.();
  await vi.advanceTimersByTimeAsync(120000);
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  expect(useChatStore.getState().buckets.A?.messages).toHaveLength(1);
  sources[0]?.onopen?.();
  sources[0]?.dispatchEvent(new MessageEvent("activity", { data: JSON.stringify({ epoch: "test", run: {
    id: "run", revision: 1, kind: "conversation", status: "running", source: { channel: "webui", kind: "user", session: "A" }, started_at: 1, entries: [],
  } }) }));
  await vi.advanceTimersByTimeAsync(120000);
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  expect(useChatStore.getState().buckets.A?.messages).toHaveLength(1);
});

it("resynchronizes lost frames without creating another live connection", async () => {
  useChatStore.getState().startSSE();
  sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  vi.mocked(chatApi.history).mockClear();
  sources[0]?.dispatchEvent(new MessageEvent("resync", { data: "{}" }));
  await vi.advanceTimersByTimeAsync(1);
  expect(chatApi.history).toHaveBeenCalledOnce();
  expect(sources).toHaveLength(1);
});

it("recovers inactive conversations with only a background delegation after reconnect", async () => {
  const store = useChatStore.getState();
  store.startSSE(); sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  useDelegationStore.getState().upsertDelegation({ delegation_id: "background", chat_id: "B", goal: "Review", context_preview: "",
    role: "leaf", task_index: 0, background: true, depth: 0, status: "running", started_at: 1 });
  vi.mocked(chatApi.delegations).mockClear();
  sources[0]!.readyState = Source.CLOSED;
  sources[0]?.onerror?.();
  await vi.advanceTimersByTimeAsync(5000);
  sources[1]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  expect(chatApi.delegations).toHaveBeenCalledWith("B");
  expect(useDelegationStore.getState().getChatDelegations("B")).toEqual([]);
  expect(useChatStore.getState().activeChatId).toBe("A");
});

it("checks accepted input immediately and keeps waiting beyond two minutes when only heartbeats arrive", async () => {
  const store = useChatStore.getState();
  store.startSSE(); sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  vi.mocked(useActivityStore.getState().load).mockClear();
  vi.mocked(chatApi.history).mockClear();
  await store.send("Queued behind other work", "User");
  await vi.advanceTimersByTimeAsync(1);
  expect(useActivityStore.getState().load).toHaveBeenCalledOnce();
  expect(chatApi.history).toHaveBeenCalledOnce();
  const folds = vi.mocked(chatApi.folds).mock.calls.length;
  const delegations = vi.mocked(chatApi.delegations).mock.calls.length;
  store.setInputDraft("A", "Keep next draft");
  for (let index = 0; index < 13; index++) {
    sources[0]?.dispatchEvent(new MessageEvent("ping"));
    await vi.advanceTimersByTimeAsync(10_000);
  }
  expect(useChatStore.getState().buckets.A).toMatchObject({ sending: true, inputDraft: "Keep next draft" });
  expect(useChatStore.getState().buckets.A?.messages).toHaveLength(1);
  expect(vi.mocked(chatApi.history).mock.calls.length).toBeGreaterThan(10);
  expect(chatApi.folds).toHaveBeenCalledTimes(folds);
  expect(chatApi.delegations).toHaveBeenCalledTimes(delegations);
  expect(chatApi.send).toHaveBeenCalledOnce();
  expect(sources).toHaveLength(1);
});

it("reconciles cancellation of an already loaded row and stops polling without a terminal event", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("Remote cancel", "User");
  const cid = store.active().sendingCid!;
  vi.mocked(chatApi.history).mockResolvedValueOnce(response([{ id: 70, cid, role: "user", content: "Remote cancel" }]));
  await store.refreshAfterReconnect("A");
  expect(store.active().messages[0]?.id).toBe(70);
  vi.mocked(chatApi.receipt).mockClear().mockResolvedValue(response({ status: "cancelled", row_id: 70, turn_id: "" }));
  await vi.advanceTimersByTimeAsync(31_500);
  expect(chatApi.receipt).toHaveBeenCalledExactlyOnceWith("A", cid);
  expect(store.active()).toMatchObject({ sending: false, sendingSince: null, messages: [{ cid, delivery: "cancelled" }] });
  expect(chatApi.send).toHaveBeenCalledOnce();
});

it("joins manual and automatic receipt checks, preserving the newer message and the other chat", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("First", "User");
  const first = store.active().sendingCid!;
  const cancelled = response({ status: "cancelled" as const, row_id: 70, turn_id: "" });
  let resolve!: (result: typeof cancelled) => void;
  vi.mocked(chatApi.receipt).mockImplementationOnce(() => new Promise(done => { resolve = done; }));
  await vi.advanceTimersByTimeAsync(10_000);
  const check = store.checkReceipt("A", first);
  await store.send("Next", "User");
  const second = store.active().sendingCid;
  store.setActiveChat("B");
  await store.loadHistory("B");
  resolve(cancelled);
  expect(await check).toBe("cancelled");
  expect(chatApi.receipt).toHaveBeenCalledOnce();
  const original = useChatStore.getState().buckets.A!;
  expect(original.messages[0]?.delivery).toBe("cancelled");
  expect(original).toMatchObject({ sending: true, sendingCid: second });
  expect(store.active().messages).toHaveLength(0);
});

it("recovers the previous pending message if the latest is cancelled, including through reconnect", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("Unanswered", "User");
  const previous = store.active().sendingCid!;
  await store.send("Discard", "User");
  const latest = store.active().sendingCid!;
  vi.mocked(chatApi.receipt).mockResolvedValueOnce(response({ status: "cancelled", row_id: 71, turn_id: "" }));
  await store.refreshAfterReconnect("A");
  expect(store.active()).toMatchObject({ sending: true, sendingCid: previous });
  expect(store.active().messages.find(m => m.cid === latest)?.delivery).toBe("cancelled");
  vi.mocked(chatApi.receipt).mockRejectedValueOnce(new Error("offline"));
  expect(await store.checkReceipt("A", previous)).toBe("unknown");
  expect(store.active().sending).toBe(true);
  vi.mocked(chatApi.receipt).mockResolvedValueOnce(response({ status: "completed", row_id: 70, turn_id: "t" }));
  await vi.advanceTimersByTimeAsync(10_001);
  expect(store.active().sending).toBe(false);
  expect(chatApi.send).toHaveBeenCalledTimes(2);
});

it.each(["delivered", "interrupted", "failed"] as const)("applies %s only to the matching input, keeping a live run", async status => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("Still working", "User");
  const cid = store.active().sendingCid!;
  const run = { ...completedRun("A"), status: "running" as const, ended_at: null, message_id: cid, can_stop: true };
  useActivityStore.setState({ runs: [run] });
  vi.mocked(chatApi.receipt).mockResolvedValueOnce(response({ status, row_id: 42, turn_id: "live" }));
  expect(await store.checkReceipt("A", cid)).toBe(status);
  sources[0]?.dispatchEvent(new MessageEvent("message_failed", { data: JSON.stringify({ chat_id: "A", message_id: cid }) }));
  expect(store.active().messages[0]?.delivery).toBe(status);
  expect(store.active().sending).toBe(false);
  expect(useActivityStore.getState().runs).toEqual([run]);
});

it("reconnects once with backoff when an activity delta has no connection baseline", async () => {
  useChatStore.getState().startSSE();
  sources[0]?.onopen?.();
  const invalid = new MessageEvent("activity_delta", { data: JSON.stringify({ epoch: "p", base_revision: 1, run: { id: "lost", revision: 2 }, entries: [], appends: [] }) });
  sources[0]?.dispatchEvent(invalid);
  sources[0]?.dispatchEvent(invalid);
  expect(sources[0]?.close).toHaveBeenCalledOnce();
  expect(useChatStore.getState().streamStatus).not.toBe("connected");
  await vi.advanceTimersByTimeAsync(5000);
  expect(sources).toHaveLength(2);
  vi.mocked(useActivityStore.getState().load).mockClear();
  sources[1]?.onopen?.();
  expect(useActivityStore.getState().load).toHaveBeenCalledOnce();
});

it("recovers completed execution after the page resumes and removes its listener on stop", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  store.startSSE();
  sources[0]?.onopen?.();
  await vi.advanceTimersByTimeAsync(1);
  vi.mocked(useActivityStore.getState().load).mockClear();
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  document.dispatchEvent(new Event("visibilitychange"));
  expect(useActivityStore.getState().load).not.toHaveBeenCalled();
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  document.dispatchEvent(new Event("visibilitychange"));
  expect(useActivityStore.getState().load).toHaveBeenCalledOnce();
  expect(sources).toHaveLength(1);
  store.stopSSE();
  document.dispatchEvent(new Event("visibilitychange"));
  expect(useActivityStore.getState().load).toHaveBeenCalledOnce();
});

it("keeps waiting after a busy hint and ignores an older turn ending after newer input", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("New correction", "User");
  const cid = useChatStore.getState().buckets.A?.messages[0]?.cid;
  vi.mocked(chatApi.history).mockResolvedValue(response([{ id: 9, cid, ts: 3, role: "user", content: "New correction" },
    { id: 10, ts: 3.1, role: "assistant", content: "Busy hint" }]));
  sources[0]?.dispatchEvent(new MessageEvent("reply", { data: JSON.stringify({ chat_id: "A", content: "Busy hint" }) }));
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  useActivityStore.setState({ runs: [completedRun("A")] });
  sources[0]?.dispatchEvent(new MessageEvent("turn_end", { data: JSON.stringify({ chat_id: "A" }) }));
  await vi.advanceTimersByTimeAsync(1);
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  useActivityStore.setState({ runs: [completedRun("A", 3.5)] });
  sources[0]?.dispatchEvent(new MessageEvent("turn_end", { data: JSON.stringify({ chat_id: "A" }) }));
  await vi.advanceTimersByTimeAsync(1);
  expect(useChatStore.getState().buckets.A?.sending).toBe(false);
  expect(useChatStore.getState().buckets.A?.messages.find((message) => message.cid === cid)?.delivery).toBe("submitted");
});

it("retains context usage for background conversations without leaking it across tabs", () => {
  const store = useChatStore.getState();
  store.startSSE();
  for (const [chat_id, tokens] of [["A", 900], ["B", 100]] as const) sources[0]?.dispatchEvent(new MessageEvent("context_usage", {
    data: JSON.stringify({ chat_id, tokens, tokens_estimated: chat_id === "A", threshold: 1000, window: 2000, percent: tokens / 10,
      route: chat_id === "A" ? { model_id: "key/backup", provider_id: "key", fallback: true, requested: "plan/first", billing: "metered" } : undefined }),
  }));
  store.setActiveChat("B");
  const state = useChatStore.getState();
  expect(state.buckets[state.activeChatId]?.contextUsage?.tokens).toBe(100);
  expect(state.buckets.A?.contextUsage?.tokens).toBe(900);
  expect(state.buckets.A?.contextUsage?.tokens_estimated).toBe(true);
  expect(state.buckets.B?.contextUsage?.tokens_estimated).toBe(false);
  expect(state.buckets.A?.contextUsage?.route?.model_id).toBe("key/backup");
  expect(state.buckets.B?.contextUsage?.route).toBeUndefined();
});

it.each(["full", "delta", "snapshot"] as const)("settles a late %s terminal after turn_end read a still-running Jev turn", async (mode) => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("first", "User");
  const cid = useChatStore.getState().buckets.A?.sendingCid;
  expect(cid).toBeTruthy();
  const emit = (event: string, data: unknown) => sources[0]?.dispatchEvent(new MessageEvent(event, { data: JSON.stringify(data) }));
  const running = { ...completedRun("A"), status: "running", ended_at: null, message_id: cid };
  emit("activity", { epoch: "jev", run: running });
  await vi.advanceTimersByTimeAsync(32);
  emit("turn_end", { chat_id: "A" });
  await vi.advanceTimersByTimeAsync(1);
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  const final = { ...running, revision: 2, status: "completed", ended_at: 4 };
  if (mode === "delta") emit("activity_delta", { epoch: "jev", base_revision: 1, run: {
    id: final.id, revision: 2, status: "completed", ended_at: 4,
  }, entries: [], appends: [] });
  else if (mode === "snapshot") emit("activity_snapshot", { epoch: "jev", revision: 2, runs: [final] });
  else emit("activity_end", { epoch: "jev", run: final });
  expect(useChatStore.getState().buckets.A).toMatchObject({ sending: false, sendingSince: null });
  expect(useActivityStore.getState().runs[0]?.status).toBe("completed");
});

it("keeps newer input during Jev until the run confirms its conversation watermark", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  await store.send("first", "User");
  const first = useChatStore.getState().buckets.A!.sendingCid;
  await vi.advanceTimersByTimeAsync(120);
  await store.send("appended", "User");
  const later = useChatStore.getState().buckets.A!.sendingCid;
  expect(later).not.toEqual(first);
  vi.mocked(chatApi.history).mockResolvedValue(response([{ id: 15, cid: later, ts: 2, role: "user", content: "appended" }]));
  const emit = (event: string, data: unknown) => sources[0]?.dispatchEvent(new MessageEvent(event, { data: JSON.stringify(data) }));
  emit("turn_end", { chat_id: "A", message_id: first });
  await vi.advanceTimersByTimeAsync(1);
  emit("activity_end", { epoch: "merge", run: { ...completedRun("A", 3), message_id: first, through_message_id: 14 } });
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  emit("activity_end", { epoch: "merge", run: { ...completedRun("B"), message_id: later, through_message_id: 15 } });
  expect(useChatStore.getState().buckets.A?.sending).toBe(true);
  emit("activity_end", { epoch: "merge", run: { ...completedRun("A"), revision: 2, message_id: first, through_message_id: 15 } });
  expect(useChatStore.getState().buckets.A?.sending).toBe(false);
});

it("clears failed submissions and matching early terminal events before history becomes available", async () => {
  const store = useChatStore.getState();
  store.startSSE();
  for (const event of ["message_failed", "turn_end"]) {
    await store.send(event, "User");
    const message_id = useChatStore.getState().buckets.A?.sendingCid;
    sources[0]?.dispatchEvent(new MessageEvent(event, { data: JSON.stringify({ chat_id: "A", message_id }) }));
    expect(useChatStore.getState().buckets.A?.sending).toBe(false);
  }
});
