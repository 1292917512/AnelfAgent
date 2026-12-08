import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import type { ActivityEntry } from "@/lib/types/activity";
import { ActivityEntryView } from "./ActivityEntryView";
import { highlightCode } from "@/lib/shiki";
import { ActivityContext } from "./ActivityContext";
import { ActivityPhase } from "./ActivityPhase";

vi.mock("@/lib/shiki", () => ({ highlightCode: vi.fn(async () => null) }));

it("shows terminal recall outcomes in the row and inspector instead of stale progress", async () => {
  const user = userEvent.setup();
  const entry: Extract<ActivityEntry, { kind: "hook" }> = {
    id: "probe", kind: "hook", ts: 1, name: "memory.probe", event: "context_prepare", mode: "sync",
    source: "internal", scope: "user_webui:1", status: "running", duration_ms: 0,
    operation: "Four lanes pending", detail: "Waiting for recall",
  };
  const view = (value: typeof entry) => <MemoryRouter><ActivityPhase entry={value} /></MemoryRouter>;
  const { rerender } = render(view(entry));
  expect(screen.getByText("Four lanes pending")).toBeTruthy();
  rerender(view({ ...entry, status: "partial", duration_ms: 3500, detail: "Budget reached; 1529 characters retained" }));
  expect(screen.queryByText("Four lanes pending")).toBeNull();
  expect(screen.getByText("Budget reached; 1529 characters retained")).toBeTruthy();
  await user.click(screen.getByRole("button"));
  expect(screen.getByRole("dialog").textContent).toContain("Budget reached; 1529 characters retained");
  rerender(view({ ...entry, status: "error", duration_ms: 3500, detail: "Backend connection refused" }));
  expect(screen.getByRole("dialog").textContent).toContain("Backend connection refused");
  expect(screen.queryByText("Four lanes pending")).toBeNull();
});

it("mounts recalled content only for expanded blocks and preserves live updates", async () => {
  const user = userEvent.setup();
  const entry: Extract<ActivityEntry, { kind: "context" }> = {
    id: "context", kind: "context", ts: 1, status: "done", duration_ms: 30, block_count: 2,
    blocks: [
      { layer: "memory", label: "Memory block", content: "Recalled detail" },
      { layer: "profile", label: "Profile block", content: "Profile detail" },
    ],
  };
  const view = (value: typeof entry) => <MemoryRouter><ActivityContext entry={value} defaultExpanded /></MemoryRouter>;
  const { container, rerender } = render(view(entry));
  expect(screen.queryByText("Recalled detail")).toBeNull();
  expect(screen.queryByText("Profile detail")).toBeNull();
  const summary = container.querySelector("summary")!;
  await user.click(summary);
  expect(await screen.findByText("Recalled detail")).toBeTruthy();
  expect(screen.queryByText("Profile detail")).toBeNull();
  rerender(view({ ...entry, blocks: [{ ...entry.blocks[0]!, content: "Updated recall" }, entry.blocks[1]!] }));
  expect(screen.getByText("Updated recall")).toBeTruthy();
  await user.click(summary);
  expect(screen.queryByText("Updated recall")).toBeNull();
});

it("renders background status compactly and mounts results only when inspected", async () => {
  const user = userEvent.setup();
  const entry: Extract<ActivityEntry, { kind: "background" }> = {
    id: "image-task", kind: "background", task_kind: "vision", ts: Date.now() / 1000,
    description: "Read error from image", status: "running",
  };
  const view = (task: typeof entry) => <MemoryRouter><ActivityEntryView entry={task} current={false} live={false} onReveal={() => {}} /></MemoryRouter>;
  const { rerender } = render(view(entry));
  expect(screen.getByText(entry.description)).toBeTruthy();
  rerender(view({ ...entry, status: "done", duration_ms: 2500, result: "Detailed image result" }));
  expect(screen.queryByText("Detailed image result")).toBeNull();
  await user.click(screen.getByRole("button", { name: /View details:/ }));
  expect(screen.getByText("Detailed image result")).toBeTruthy();
});

it("preserves explicit reasoning expansion when the model completes", async () => {
  const user = userEvent.setup();
  const entry: Extract<ActivityEntry, { kind: "model" }> = { id: "llm", kind: "model", ts: Date.now() / 1000, name: "Test model", status: "running" };
  const thoughts: Extract<ActivityEntry, { kind: "thinking" }>[] = [{ id: "thought", kind: "thinking", ts: entry.ts, content: "Inspecting execution evidence." }];
  const view = (model: typeof entry) => <MemoryRouter><ActivityEntryView entry={model} thoughts={thoughts} current live onReveal={() => {}} /></MemoryRouter>;
  const { rerender } = render(view(entry));
  expect(screen.getByText(thoughts[0]!.content)).toBeTruthy();
  const toggle = screen.getByRole("button", { expanded: true });
  expect(toggle.textContent).toContain("Test model");
  await user.click(toggle);
  await user.click(screen.getByRole("button", { expanded: false }));
  rerender(view({ ...entry, status: "done", duration_ms: 1200 }));
  expect(screen.getByText(thoughts[0]!.content)).toBeTruthy();
  expect(screen.getByText("Thought complete")).toBeTruthy();
  rerender(view({ ...entry, status: "done", duration_ms: 1200 }));
  expect(screen.getByRole("button", { expanded: true })).toBeTruthy();
  rerender(view({ ...entry, status: "interrupted", duration_ms: 1200 }));
  expect(screen.queryByText("Thought complete")).toBeNull();
  expect(screen.getByText("Interrupted")).toBeTruthy();
});

it("keeps measured timing in details and does not infer missing timing or cache usage", async () => {
  const user = userEvent.setup();
  const entry: Extract<ActivityEntry, { kind: "model" }> = { id: "timing", kind: "model", ts: 1, name: "Timing model", status: "done",
    duration_ms: 24000, ttft_ms: 2000, usage: { total_input_tokens: 1000, cache_read_input_tokens: 950,
      cache_creation_input_tokens: 40, cache_observable: true } };
  const view = (model: typeof entry) => <MemoryRouter><ActivityEntryView entry={model} live={false} current onReveal={() => {}} /></MemoryRouter>;
  const { rerender } = render(view(entry));
  expect(screen.queryByText("Before first output 2s")).toBeNull();
  await user.click(screen.getByRole("button", { name: /View details: Timing model/ }));
  expect(screen.getByText("Before first output 2s")).toBeTruthy();
  expect(screen.getByText("After first output 22s")).toBeTruthy();
  expect(screen.getByText("Cache read 950 tokens · 95%")).toBeTruthy();
  expect(screen.getByText("Cache write 40 tokens")).toBeTruthy();
  rerender(view({ ...entry, ttft_ms: null, usage: { total_input_tokens: 1000, cache_observable: false } }));
  expect(screen.queryByText("Before first output 2s")).toBeNull();
  expect(screen.queryByText("After first output 22s")).toBeNull();
  expect(screen.queryByText("Cache read 950 tokens · 95%")).toBeNull();
  expect(screen.queryByText("Cache write 40 tokens")).toBeNull();
});

it("defers code highlighting in an open reasoning inspector until the model finishes", async () => {
  const user = userEvent.setup();
  vi.mocked(highlightCode).mockClear();
  const model: Extract<ActivityEntry, { kind: "model" }> = { id: "live", kind: "model", name: "Live model", status: "running", ts: 1 };
  const view = (status: string, count: number) => <MemoryRouter><ActivityEntryView entry={{ ...model, status }}
    thoughts={[{ id: "thought", kind: "thinking", ts: 1, content: `\`\`\`python\nvalue = ${count}\n\`\`\`` }]} current live={status === "running"} onReveal={() => {}} /></MemoryRouter>;
  const { rerender } = render(view("running", 0));
  await user.click(screen.getByRole("button", { name: /View details: Live model/ }));
  for (let index = 1; index <= 20; index++) rerender(view("running", index));
  expect(highlightCode).not.toHaveBeenCalled();
  rerender(view("done", 20));
  await waitFor(() => expect(highlightCode).toHaveBeenCalled());
  expect(screen.getByRole("dialog").textContent).toContain("value = 20");
});

it("shows the live sent thinking level and reconciles it with the final model and cache rate", () => {
  const entry: Extract<ActivityEntry, { kind: "model" }> = {
    id: "jev", kind: "model", ts: 1, name: "First", status: "running", reasoning_effort: "low",
  };
  const view = (model: typeof entry) => <MemoryRouter><ActivityEntryView entry={model} live={false} current onReveal={() => {}} /></MemoryRouter>;
  const { rerender } = render(view(entry));
  expect(screen.getByText("Thinking Low")).toBeTruthy();
  rerender(view({ ...entry, status: "done", name: "Backup", reasoning_effort: "off",
    usage: { total_input_tokens: 50, cache_read_input_tokens: 10, cache_observable: true } }));
  expect(screen.queryByText("Thinking Low")).toBeNull();
  expect(screen.getByText("Thinking Off")).toBeTruthy();
  expect(screen.getByText(/Cache.*20%/)).toBeTruthy();
  rerender(view({ ...entry, reasoning_effort: "on" }));
  expect(screen.getByText("Thinking On")).toBeTruthy();
  rerender(view({ ...entry, reasoning_effort: "" }));
  expect(screen.getByText("Thinking Default")).toBeTruthy();
  rerender(view({ ...entry, reasoning_effort: undefined }));
  expect(screen.queryByText("Thinking Default")).toBeNull();
});
