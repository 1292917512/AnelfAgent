import { expect, it } from "vitest";
import { runtimeInbox } from "./runtime-queries";
import type { AgentStatusResponse, ThinkingSnapshot } from "./types";

const summary = (count: number, sampled: number, received: number) => ({
  dataUpdatedAt: received, isSuccess: true,
  data: { ready: true, status: {
    status: "running", uptime: 100, message_count: 10, error_count: 0, last_message_time: 0,
    last_error: "", queue_size: 0, mind_phase: count ? "llm_calling" : "idle", pending_sessions: count,
    oldest_direct_wait_seconds: count ? 325 : 0, inbox_at: sampled,
  } } satisfies AgentStatusResponse,
});

const detail = (sampled: number, received: number, unseen = 2) => ({
  dataUpdatedAt: received, isSuccess: true,
  data: {
    inbox_at: sampled,
    attention: [{ scope: "main", state: "active", elapsed_seconds: 75, selected: [] }],
    pending_messages: [
      { scope: "a", preview: "first", adapter_key: "qq", kind: "direct", state: "seen", waiting_seconds: 325 },
      { scope: "b", preview: "new", adapter_key: "qq", kind: "mention", state: "pending", waiting_seconds: 90, unseen_seconds: unseen },
      { scope: "c", preview: "info", adapter_key: "qq", kind: "activity", state: "activity", waiting_seconds: 600 },
    ],
  } satisfies ThinkingSnapshot,
});

it("uses server sample order even when replies arrive out of order", () => {
  const before = detail(10, 50);
  const changed = runtimeInbox(summary(2, 11, 20), before);
  expect(changed.count).toBe(2);
  expect(changed.snapshot?.pending_messages).toEqual([]);
  expect(before.data.pending_messages).toHaveLength(3);
  const drained = runtimeInbox(summary(0, 12, 21), before);
  expect(drained.snapshot?.attention).toEqual([]);
  expect(drained.wait).toBe(0);
  const active = runtimeInbox(summary(0, 10, 60), detail(11, 20));
  expect(active.snapshot?.attention).toHaveLength(1);
  expect(active.count).toBe(3);
  expect(active.wait).toBe(325);
});

it("measures an unseen correction separately from the total wait and ignores chatter", () => {
  const current = summary(3, 19, 40);
  expect(runtimeInbox(current, detail(20, 30))).toMatchObject({ wait: 325, unseen: 2, delayed: false });
  expect(runtimeInbox(current, detail(20, 30, 17))).toMatchObject({ wait: 325, unseen: 17, delayed: true });
});

it("shows a long unhandled wait independently of a fresh correction and hides intentional deferrals", () => {
  const message = { scope: "a", preview: "hello", adapter_key: "webui", kind: "direct" as const,
    waiting_seconds: 831, unhandled_seconds: 831, unseen_seconds: 2 };
  const inbox = (state: "seen" | "pending" | "deferred" | "presenting", selected: string[] = []) =>
    runtimeInbox(summary(1, 19, 40), { ...detail(20, 30), data: {
      inbox_at: 20,
      attention: [{ scope: "background", task_name: "maintenance", state: "active", elapsed_seconds: 851, selected }],
      pending_messages: [{ ...message, state }],
    } });
  expect(inbox("pending")).toMatchObject({ unseen: 2, attentionWait: 831 });
  expect(inbox("seen").attentionWait).toBe(831);
  expect(inbox("deferred").attentionWait).toBe(0);
  expect(inbox("presenting").attentionWait).toBe(0);
  expect(inbox("seen", ["a"]).attentionWait).toBe(0);
  message.unhandled_seconds = 2;
  expect(inbox("pending").attentionWait).toBe(0);
});

it("uses updated unseen times even when only the summary is polling", () => {
  const current = summary(3, 21, 25);
  const status = { ...current.data.status, inbox_revision: 4, oldest_unseen_seconds: 0 };
  const recent = { ...current, data: { ...current.data, status } };
  const old = detail(20, 30, 65);
  expect(runtimeInbox(recent, old)).toMatchObject({ wait: 325, unseen: 0, delayed: false });
  const stale = { ...old, data: { ...old.data, inbox_revision: 3 } };
  expect(runtimeInbox(recent, stale)).toMatchObject({ count: 3, snapshot: { pending_messages: [] } });
});
