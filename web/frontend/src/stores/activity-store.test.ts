import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ActivityDelta, ActivityRun } from "@/lib/types/activity";
import { ActivityStreamDecoder } from "@/lib/activity-stream";
import { useActivityStore } from "./activity-store";
import { api } from "@/lib/api/client";

vi.mock("@/lib/api/client", () => ({ api: { get: vi.fn(), delete: vi.fn() } }));
const run = (id: string, revision: number, status = "running"): ActivityRun => ({
  id, revision, status, scope: "group_qq:42", origin_scope: "group_qq:42", source: { scope: "group_qq:42", kind: "group", channel: "qq", target: "42", session: "" },
  actor: "", label: "Review deployment", kind: "conversation", input: "Review deployment", owner_id: "", parent_id: "", started_at: 10, updated_at: 12, ended_at: null, entries: [], entry_count: 0, truncated: false,
});
beforeEach(() => { vi.clearAllMocks(); useActivityStore.setState({ epoch: "", snapshotRevision: 0, syncedAt: 0, checkedAt: 0, runs: [], loaded: false, loading: false, clearing: false, error: null }); });
afterEach(() => { vi.useRealTimers(); });

it("rejects ambiguous patches without advancing the stream baseline", () => {
  const decoder = new ActivityStreamDecoder();
  const text = { id: "a", kind: "text" as const, content: "A", ts: 1 };
  const other = { ...text, id: "b", content: "B" };
  const baseline = decoder.receive("p", { ...run("r", 1), entries: [text, other], entry_count: 2 });
  const delta: ActivityDelta = {
    epoch: "p", base_revision: 1, run: { id: "r", revision: 2 }, entries: [], appends: [],
  };
  const append = { id: "b", text: "2" };
  for (const patch of [
    { entries: [{ ...text, id: "unlisted" }] },
    { entries: [text, text] },
    { entry_order: ["a", "a"] },
    { entry_order: ["a"], appends: [append] },
    { entries: [other], appends: [append] },
    { appends: [append, append] },
    { appends: [{ id: "lost", text: "x" }] },
  ]) expect(decoder.apply({ ...delta, ...patch })).toBeNull();

  const updated = decoder.apply({ ...delta, appends: [append] })!;
  expect(updated.entries[0]).toBe(text);
  expect(updated.entries[1]).toMatchObject({ content: "B2" });
  expect(baseline.entries).toEqual([text, other]);
  const meta = decoder.apply({ ...delta, base_revision: 2, run: { id: "r", revision: 3, status: "completed" } })!;
  expect(meta.entries).toBe(updated.entries);
  const reordered = decoder.apply({ ...delta, base_revision: 3, run: { id: "r", revision: 4 },
    entry_order: ["b", "c", "a"], entries: [{ ...text, id: "c" }], appends: [{ id: "a", text: "1" }],
  })!;
  expect(reordered.entries).toEqual([{ ...other, content: "B2" }, { ...text, id: "c" }, { ...text, content: "A1" }]);
});

it("merges HTTP deltas, removes evicted rounds and keeps newer live updates without resending old content", async () => {
  const store = useActivityStore.getState();
  const stable = run("stable", 1, "completed");
  store.restore({ epoch: "p", revision: 3, runs: [stable, run("removed", 2), run("live", 3)] });
  store.receive("p", run("live", 6, "completed"));
  vi.mocked(api.get).mockResolvedValueOnce({ data: { epoch: "p", revision: 5, retained_ids: ["stable", "live"], runs: [run("live", 5)] } });
  await store.load();
  expect(api.get).toHaveBeenCalledWith("/workspace/activity", { params: { epoch: "p", since_revision: 3 } });
  expect(useActivityStore.getState().runs.map((item) => item.id)).toEqual(["live", "stable"]);
  expect(useActivityStore.getState().runs.find((item) => item.id === "stable")).toBe(stable);
  expect(useActivityStore.getState().runs.find((item) => item.id === "live")?.status).toBe("completed");
  const records = useActivityStore.getState().runs;
  vi.mocked(api.get).mockResolvedValueOnce({ data: { epoch: "p", revision: 6, retained_ids: ["stable", "live"], runs: [] } });
  await store.load();
  expect(useActivityStore.getState().runs).toBe(records);
  store.restore({ epoch: "new", revision: 0, runs: [] });
  expect(useActivityStore.getState().runs).toEqual([]);
});

it("retains the entry list for metadata-only revisions and replaces it for content or order changes", () => {
  const store = useActivityStore.getState();
  const record = { ...run("a", 1), entries: [{ id: "text", kind: "text" as const, ts: 1, content: "First" }] };
  store.receive("p", record);
  const original = useActivityStore.getState().runs[0]!.entries;
  store.receive("p", { ...record, revision: 2, updated_at: 20, entries: record.entries.map((entry) => ({ ...entry })) });
  expect(useActivityStore.getState().runs[0]!.entries).toBe(original);
  store.receive("p", { ...record, revision: 3, entries: [{ ...record.entries[0]!, content: "Changed" }] });
  expect(useActivityStore.getState().runs[0]!.entries).not.toBe(original);
  expect(useActivityStore.getState().runs[0]!.entries[0]).toMatchObject({ content: "Changed" });
  const changed = useActivityStore.getState().runs[0]!.entries[0]!;
  store.receive("p", { ...record, revision: 4, entries: [{ ...changed, id: "other" }, { ...changed }] });
  expect(useActivityStore.getState().runs[0]!.entries[1]).toBe(changed);
});

it("bounds snapshot recovery even while another channel continues streaming", async () => {
  vi.useFakeTimers(); vi.setSystemTime(0);
  const store = useActivityStore.getState();
  const child = { ...run("child", 1), kind: "delegation" };
  store.restore({ epoch: "p", revision: 1, runs: [child] });
  vi.mocked(api.get).mockResolvedValue({ data: { epoch: "p", revision: 32, runs: [run("child", 32, "completed"), run("other", 31)] } });
  for (let second = 1; second <= 29; second++) {
    vi.advanceTimersByTime(1000);
    store.receive("p", run("other", second + 1));
    await store.reconcile();
  }
  expect(api.get).not.toHaveBeenCalled();
  vi.advanceTimersByTime(1000);
  await Promise.all([store.reconcile(), store.reconcile(true)]);
  expect(api.get).toHaveBeenCalledOnce();
  expect(useActivityStore.getState().runs.find((item) => item.id === "child")?.status).toBe("completed");
});

it("discovers idle maintenance and shares the global snapshot across waiting conversations", async () => {
  vi.useFakeTimers(); vi.setSystemTime(0);
  const store = useActivityStore.getState();
  store.restore({ epoch: "p", revision: 0, runs: [] });
  vi.mocked(api.get).mockResolvedValue({ data: { epoch: "p", revision: 1, runs: [{ ...run("compact", 1), kind: "maintenance" }] } });
  vi.advanceTimersByTime(30_000);
  await store.reconcile();
  expect(useActivityStore.getState().runs[0]?.kind).toBe("maintenance");
  vi.advanceTimersByTime(10_000);
  await store.reconcile(true);
  vi.advanceTimersByTime(5000);
  await store.reconcile(true);
  expect(api.get).toHaveBeenCalledTimes(2);
});

it("clears earlier records without stale snapshots or queued frames bringing them back", async () => {
  const store = useActivityStore.getState();
  const previous = run("previous", 1, "completed");
  const current = run("current", 2);
  store.restore({ epoch: "p", revision: 2, runs: [previous, current] });
  vi.mocked(api.delete).mockResolvedValueOnce({ data: { epoch: "p", revision: 3, runs: [current] } });
  await store.clearHistory();
  expect(api.delete).toHaveBeenCalledWith("/workspace/activity/history");
  store.restore({ epoch: "p", revision: 2, runs: [previous, current] });
  store.receive("p", previous);
  expect(useActivityStore.getState().runs).toEqual([current]);
  store.receive("p", { ...current, revision: 4, status: "completed" });
  expect(useActivityStore.getState().runs[0]?.status).toBe("completed");
  vi.mocked(api.delete).mockResolvedValueOnce({ data: { epoch: "p", revision: 5, runs: [] } });
  await store.clearHistory();
  store.receive("p", { ...current, revision: 4, status: "completed" });
  store.restore({ epoch: "p", revision: 3, runs: [current] });
  expect(useActivityStore.getState().runs).toEqual([]);
  store.receive("p", run("new-round", 6));
  expect(useActivityStore.getState().runs.map((item) => item.id)).toEqual(["new-round"]);
  expect(useActivityStore.getState().clearing).toBe(false);
});

it("keeps all records when clearing fails", async () => {
  const store = useActivityStore.getState();
  store.receive("p", run("current", 1));
  vi.mocked(api.delete).mockRejectedValueOnce(new Error("Offline"));
  await store.clearHistory();
  expect(useActivityStore.getState().runs).toHaveLength(1);
  expect(useActivityStore.getState().error).toBeInstanceOf(Error);
  expect(useActivityStore.getState().clearing).toBe(false);
});

it("merges live updates with a delayed snapshot without reviving completed tools", () => {
  const store = useActivityStore.getState();
  store.receive("process", run("qq", 5, "completed"));
  store.receive("process", run("web", 6));
  store.restore({ epoch: "process", revision: 4, runs: [run("qq", 3)] });
  store.receive("process", run("qq", 2));
  expect(useActivityStore.getState().runs.map((item) => [item.id, item.revision, item.status])).toEqual([["qq", 5, "completed"], ["web", 6, "running"]]);
});

it("shares the pending snapshot request until every caller can read its result", async () => {
  let finish = () => {};
  vi.mocked(api.get).mockImplementationOnce(() => new Promise((resolve) => {
    finish = () => resolve({ data: { epoch: "p", revision: 1, runs: [run("current", 1)] } });
  }));
  const first = useActivityStore.getState().load();
  let secondDone = false;
  const second = useActivityStore.getState().load().then(() => { secondDone = true; });
  await Promise.resolve();
  try {
    expect(secondDone).toBe(false);
    expect(api.get).toHaveBeenCalledTimes(1);
  } finally { finish(); }
  await Promise.all([first, second]);
  expect(secondDone).toBe(true);
  expect(useActivityStore.getState().runs[0]?.id).toBe("current");
});

it("preserves unchanged record and list references across snapshot refreshes", () => {
  const store = useActivityStore.getState();
  const record = run("current", 1);
  store.receive("p", record);
  const records = useActivityStore.getState().runs;
  store.restore({ epoch: "p", revision: 1, runs: [{ ...record, entries: [] }] });
  expect(useActivityStore.getState().runs).toBe(records);
  expect(useActivityStore.getState().runs[0]).toBe(record);
  store.restore({ epoch: "p", revision: 2, runs: [{ ...record, revision: 2, status: "completed" }] });
  expect(useActivityStore.getState().runs[0]?.status).toBe("completed");
});

it("reuses completed steps across streamed progress, entry eviction and terminal snapshots", () => {
  const store = useActivityStore.getState();
  const initial: ActivityRun = { ...run("current", 1), entries: [
    { id: "old", kind: "text", ts: 1, content: "Earlier" },
    { id: "tool", kind: "tool", ts: 2, name: "inspect", arguments: "{}", targets: [{ key: "path", value: "notes.md" }], request_id: "request", status: "done", result: "Complete" },
    { id: "thought", kind: "thinking", ts: 3, content: "Checking" },
  ] };
  store.receive("p", initial);
  const updated: ActivityRun = JSON.parse(JSON.stringify(initial));
  updated.revision = 2;
  updated.entries.shift();
  const thought = updated.entries[1];
  if (thought?.kind === "thinking") thought.content += " results";
  store.receive("p", updated);
  const received = useActivityStore.getState().runs[0]!;
  expect(received.entries[0]).toBe(initial.entries[1]);
  expect(received.entries[1]).not.toBe(initial.entries[2]);
  expect(received.source).toBe(initial.source);
  const finished = { ...JSON.parse(JSON.stringify(received)), status: "completed", revision: 3, ended_at: 15 };
  store.restore({ epoch: "p", revision: 3, runs: [finished] });
  expect(useActivityStore.getState().runs[0]?.status).toBe("completed");
  expect(useActivityStore.getState().runs[0]?.entries[0]).toBe(initial.entries[1]);
  expect(useActivityStore.getState().runs[0]?.entries[1]).toBe(received.entries[1]);
});

it("does not attach an old request failure to a recovered server process", async () => {
  const store = useActivityStore.getState();
  store.restore({ epoch: "old", revision: 1, runs: [] });
  let fail = () => {};
  vi.mocked(api.get).mockImplementationOnce(() => new Promise((_, reject) => {
    fail = () => reject(new Error("Old connection closed"));
  }));
  const request = store.load();
  store.restore({ epoch: "new", revision: 1, runs: [run("recovered", 1)] });
  fail();
  await request;
  expect(useActivityStore.getState().error).toBeNull();
  expect(useActivityStore.getState().runs[0]?.id).toBe("recovered");
});

it("replaces stale running state when the server process changes", () => {
  const store = useActivityStore.getState();
  store.receive("old", run("old", 100));
  store.restore({ epoch: "new", revision: 1, runs: [run("new", 1)] });
  expect(useActivityStore.getState().runs.map((item) => item.id)).toEqual(["new"]);
});

it("limits completed records without evicting active work", () => {
  const store = useActivityStore.getState();
  store.receive("process", run("active", 1));
  for (let n = 0; n < 50; n++) store.receive("process", { ...run(String(n), n + 2, "completed"), started_at: n + 11 });
  expect(useActivityStore.getState().runs).toHaveLength(20);
  expect(useActivityStore.getState().runs[0]?.id).toBe("active");
});

it("also bounds active records and clears every record after a process restart", () => {
  const store = useActivityStore.getState();
  for (let n = 0; n < 50; n++) store.receive("process", { ...run(String(n), n + 1), started_at: n });
  expect(useActivityStore.getState().runs).toHaveLength(20);
  store.restore({ epoch: "restarted", revision: 0, runs: [] });
  expect(useActivityStore.getState().runs).toEqual([]);
});

it("keeps available records and permits retry when a snapshot fails", async () => {
  useActivityStore.getState().receive("p", run("active", 1));
  vi.mocked(api.get).mockRejectedValueOnce(new Error("Offline"));
  await useActivityStore.getState().load();
  expect(useActivityStore.getState().runs).toHaveLength(1);
  expect(useActivityStore.getState().error).toBeInstanceOf(Error);
  expect(useActivityStore.getState().loading).toBe(false);
});
