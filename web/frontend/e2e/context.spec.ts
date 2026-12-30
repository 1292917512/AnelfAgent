import AxeBuilder from "@axe-core/playwright";
import { test, expect, openWebChat } from "./fixtures";
import type { ContextSnapshotData } from "../src/lib/types";

const snapshot: ContextSnapshotData = {
  captured_at: 1770000000, model: "research-model", model_context_window: 128000,
  estimated_tokens: 50000, message_count: 35, tool_count: 2, tool_names: ["read_file", "search"], tools: [],
  sections: [
    { layer: "stable", label: "Stable instructions", count: 1, chars: 12000, estimated_tokens: 4000, stable_count: 1, volatility_label: "Static", messages: [{ role: "system", content: "Stable instructions" }] },
    { layer: "conversation", label: "Conversation", count: 30, chars: 100000, estimated_tokens: 40000, stable_count: 28, volatility_label: "Append only", messages: [{ role: "user", content: "Review the workspace" }] },
    { layer: "provider", label: "Live workspace", count: 1, chars: 3000, estimated_tokens: 1000, stable_count: 0, volatility_label: "Every round", messages: [{ role: "system", content: "Current workspace state" }] },
  ],
};

test("provider budget distinguishes fitted facts, skipped sources and idle sources", async ({ page }) => {
  const item = { tokens: 0, bytes: 0, cost_ms: 0, ready: true, call_count: 1, active: true };
  await page.route("**/api/context/providers", (route) => route.fulfill({ json: {
    total_budget: 700, current_used: 620, requested_tokens: 1100, peak_used: 650, providers: [
      { ...item, name: "memory_deep_probe", requested_tokens: 900, tokens: 620, injecting: true },
      { ...item, name: "snapshot", requested_tokens: 200, omitted_by_budget: true },
      { ...item, name: "idle_provider" },
    ],
  } }));
  await page.goto("/webui/context?tab=providers");
  await expect(page.getByText("Requested 1100 tokens")).toBeVisible();
  await expect(page.getByRole("button", { name: /memory_deep_probe/ })).toContainText("Shortened");
  await expect(page.getByRole("button", { name: /snapshot.*Omitted for budget/ })).toContainText("200 → 0t");
  await expect(page.getByRole("button", { name: /idle_provider/ })).toContainText("Idle");
});

test("cache history waits for its own response and keeps unlinked usage unknown", async ({ page }) => {
  let completed = false;
  const recent = { sample_count: 0, avg_cache_hit_rate: 0, total_prompt_tokens: 0, total_cache_read_tokens: 0, total_cache_creation_tokens: 0, no_usage_count: 0 };
  const cache = () => ({ status: completed ? "completed" : "pending", recent,
    estimated_cacheable_prefix_tokens: null,
    call: completed ? { call_id: "current", model: "actual-model", ts: 1, prompt_tokens: 1000, cache_read_input_tokens: 830, cache_creation_input_tokens: 120, cache_hit_rate: 0.83 } : null });
  await page.route("**/api/context/snapshots", (route) => route.fulfill({ json: { snapshots: [
    { ...snapshot, filename: "current.json", call_id: "current", model: completed ? "actual-model" : "requested-model", cache_status: completed ? "completed" : "pending", cache_hit_rate: completed ? 0.83 : null },
    { ...snapshot, filename: "legacy.json", model: "legacy-model", cache_status: "unlinked", cache_hit_rate: null },
  ] } }));
  await page.route("**/api/context/snapshots/current.json", (route) => route.fulfill({ json: {
    ...snapshot, call_id: "current", model: completed ? "actual-model" : "requested-model", cache: cache(),
  } }));
  await page.route("**/api/context/snapshots/legacy.json", (route) => route.fulfill({ json: {
    ...snapshot, cache: { recent, estimated_cacheable_prefix_tokens: null,
      last_call: { cache_hit_rate: 0.99, cache_read_input_tokens: 990 } },
  } }));
  await page.goto("/webui/context?tab=history");
  await expect(page.getByText("Awaiting this response", { exact: true })).toBeVisible();
  await page.getByRole("button").filter({ hasText: "requested-model" }).click();
  await expect(page.getByText("Awaiting this response", { exact: true })).toBeVisible();
  completed = true;
  await expect(page.getByText("83%", { exact: true })).toBeVisible();
  await expect(page.getByText("Cache tokens written", { exact: true })).toBeVisible();
  await expect(page.getByText("120", { exact: true })).toBeVisible();
  await expect(page.getByText("actual-model", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Back to list/ }).click();
  await page.getByRole("button").filter({ hasText: "legacy-model" }).click();
  await expect(page.getByText("Response not linked", { exact: true })).toBeVisible();
  await expect(page.getByText("99%", { exact: true })).toHaveCount(0);
});

test("context is independent, shows window composition and follows server capture state", async ({ page }, info) => {
  let armed = false;
  const provider_cache = {
    sample_count: 3, missing_usage_count: 1, observable_count: 2, avg_cache_hit_rate: 0.45,
    weighted_cache_hit_rate: 0.8212, uncached_input_tokens: 2345,
    reply: {
      sample_count: 5, missing_usage_count: 1, observable_count: 4, avg_cache_hit_rate: 0.9,
      weighted_cache_hit_rate: 0.95, uncached_input_tokens: 1450,
      groups: [
        { kind: "reply", phase: "follow_up", model: "reply-model", protocol: "responses", request_change: "stable",
          sample_count: 3, observable_count: 3, weighted_cache_hit_rate: 0.97 },
        { kind: "reply", phase: "follow_up", model: "reply-model", protocol: "responses", request_change: "append",
          sample_count: 2, missing_usage_count: 1, observable_count: 1, weighted_cache_hit_rate: 0.7 },
      ],
    },
    groups: [
      { kind: "reply", phase: "first", model: "chat-model", protocol: "responses", sample_count: 2,
        observable_count: 2, weighted_cache_hit_rate: 0.8212, uncached_input_tokens: 2345, median_ttft_ms: 880 },
      { kind: "reflect", phase: "follow_up", model: "unmeasured", protocol: "chat_completions",
        sample_count: 1, missing_usage_count: 1, observable_count: 0, weighted_cache_hit_rate: null },
    ],
  };
  await page.route("**/api/context/snapshot", (route) => route.fulfill({ json: {
    status: { armed, continuous: false, provider_cache }, snapshot,
  } }));
  await page.route("**/api/context/snapshot/arm", (route) => { armed = true; return route.fulfill({ json: { armed } }); });
  await page.goto("/webui/context");
  const replies = page.locator("summary").filter({ hasText: "Last 6 reply calls" });
  await expect(replies).toContainText("95%");
  await expect(replies).toContainText("4 / 6");
  await replies.click();
  await expect(page.getByRole("row", { name: /reply-model.*Tool definitions unchanged/ })).toContainText("97%");
  await expect(page.getByRole("row", { name: /reply-model.*Tools appended/ })).toContainText("70%");
  await page.getByRole("button", { name: /All calls/ }).click();
  await expect(page.getByRole("row", { name: /reply-model/ })).toHaveCount(0);
  const overview = page.locator("summary").filter({ hasText: "Last 4 model calls" });
  await expect(overview).toContainText("82.1%");
  await expect(overview).toContainText("45%");
  await expect(overview).toContainText("2 / 4");
  await expect(page.getByRole("row", { name: /chat-model/ })).toContainText("First round");
  await expect(page.getByRole("row", { name: /unmeasured/ })).toContainText("—");
  const groups = page.getByRole("table").filter({ hasText: "unmeasured" });
  await expect(groups).toBeVisible();
  expect(await groups.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
  await groups.screenshot({ path: info.outputPath("cache-groups.png") });
  const window = page.getByRole("region", { name: "Context window" });
  await expect(window).toContainText("50,000");
  await expect(window).toContainText("78,000 available");
  await window.getByRole("button", { name: /Stable instructions/ }).click();
  await expect(window.getByRole("status")).toContainText("1 unchanged messages");
  await page.getByRole("button", { name: "Start Capture", exact: true }).click();
  await expect(page.getByRole("button", { name: "Cancel", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Session List", exact: true })).toHaveCount(0);
  const axe = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(axe.violations.map((violation) => ({ id: violation.id, nodes: violation.nodes.map((node) => ({ target: node.target, summary: node.failureSummary })) }))).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("context.png") });
});

test("a late history response cannot replace the newly selected snapshot", async ({ page }) => {
  let release!: () => void;
  const waiting = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/context/snapshots", (route) => route.fulfill({ json: { snapshots: [
    { ...snapshot, filename: "first.json", model: "first-model" },
    { ...snapshot, filename: "second.json", model: "second-model" },
  ] } }));
  await page.route("**/api/context/snapshots/first.json", async (route) => { await waiting; await route.fulfill({ json: { ...snapshot, model: "first-model" } }); });
  await page.route("**/api/context/snapshots/second.json", (route) => route.fulfill({ json: { ...snapshot, model: "second-model" } }));
  await page.goto("/webui/context?tab=history");
  await page.getByRole("button").filter({ hasText: "first-model" }).click();
  await page.getByRole("button", { name: /Back to list/ }).click();
  await page.getByRole("button").filter({ hasText: "second-model" }).click();
  await expect(page.getByText("second-model", { exact: true })).toBeVisible();
  release();
  await expect(page.getByText("first-model", { exact: true })).toHaveCount(0);
  await expect(page.getByText("second-model", { exact: true })).toBeVisible();
});

test("file references stay inline and directory clicks select the project root", async ({ page, isMobile }, info) => {
  await page.route("**/api/workspace/tree?**", (route) => {
    const path = new URL(route.request().url()).searchParams.get("path") ?? "";
    return route.fulfill({ json: { path, children: path === "docs"
      ? [{ name: "guide.md", path: "docs/guide.md", type: "file", size: 100, modified: 0 }]
      : [{ name: "docs", path: "docs", type: "dir", has_children: true, modified: 0 }], truncated: false } });
  });
  await page.route("**/api/chat/history?**", (route) => route.fulfill({ json: [{ id: 1, role: "user", content: "Please review **these files**:\n\n- [Project docs](./project%3Adir%3Adocs) with notes\n- [Draft \\[1\\]](./note%20%281%29.txt)\n\n`[literal](./note.txt)`", ts: 1770000000 }] }));
  await page.goto("/webui/");
  await openWebChat(page);
  const ref = page.getByRole("button", { name: /Project docs/ });
  await expect(ref).toBeVisible();
  await expect(ref.locator("..")).toContainText("with notes");
  await expect(page.getByRole("button", { name: /literal/ })).toHaveCount(0);
  await ref.click();
  await expect(page.getByRole("button", { name: "Project", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Project", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("treeitem").filter({ hasText: "guide.md" })).toBeVisible();
  if (isMobile) {
    await page.getByRole("dialog").getByRole("button", { name: "Close", exact: true }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await openWebChat(page);
    await ref.click();
    await expect(page.getByRole("treeitem").filter({ hasText: "guide.md" })).toBeVisible();
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("workspace.png") });
});

test("dark context remains readable on a narrow viewport", async ({ page }, info) => {
  await page.addInitScript(() => localStorage.setItem("theme", "dark"));
  if (info.project.name === "desktop") await page.setViewportSize({ width: 900, height: 900 });
  await page.route("**/api/context/snapshot", (route) => route.fulfill({ json: { status: { armed: false, continuous: false }, snapshot } }));
  await page.goto("/webui/context");
  await expect(page.getByRole("region", { name: "Context window" })).toBeVisible();
  const axe = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(axe.violations.map((violation) => ({ id: violation.id, nodes: violation.nodes.map((node) => node.failureSummary) }))).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("context-dark.png") });
});

test("desktop navigation only expands explicitly and preserves the workspace", async ({ page }, info) => {
  test.skip(info.project.name !== "desktop", "Desktop navigation");
  await page.goto("/webui/");
  const sidebar = page.locator(".app-sidebar");
  await expect(sidebar).toHaveCSS("width", "68px");
  await page.getByRole("button", { name: "Workspace files", exact: true }).click();
  await expect(page.getByRole("treeitem").filter({ hasText: "note.txt" })).toBeVisible();
  const bounds = await page.getByRole("main").boundingBox();
  await sidebar.hover();
  await expect(sidebar).toHaveCSS("width", "68px");
  expect(await page.getByRole("main").boundingBox()).toEqual(bounds);
  const expand = sidebar.getByRole("button", { name: "Expand sidebar", exact: true });
  await expand.focus();
  await expect(sidebar).toHaveCSS("width", "68px");
  await page.keyboard.press("Enter");
  await expect(sidebar).toHaveCSS("width", "236px");
  await expect(page.getByRole("treeitem").filter({ hasText: "note.txt" })).toBeVisible();
  await sidebar.getByRole("button", { name: "Collapse sidebar", exact: true }).click();
  expect(await page.getByRole("main").boundingBox()).toEqual(bounds);
});

test("tablet workspace uses an editor overlay and keeps the conversation width", async ({ page }, info) => {
  test.skip(info.project.name !== "desktop", "Tablet layout uses a desktop pointer");
  await page.setViewportSize({ width: 900, height: 900 });
  await page.goto("/webui/");
  await page.getByRole("button", { name: "Workspace files", exact: true }).click();
  const files = page.getByRole("dialog", { name: "Workspace files", exact: true });
  await expect(files).toBeVisible();
  await files.getByRole("treeitem").filter({ hasText: "note.txt" }).click();
  const editor = page.getByRole("dialog", { name: "note.txt", exact: true });
  await expect(editor).toBeVisible();
  await expect(editor.locator(".cm-content")).toHaveText("workspace content");
  await page.screenshot({ path: info.outputPath("workspace-tablet.png") });
  await editor.getByRole("button", { name: "Collapse panel (tabs kept)" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await openWebChat(page);
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("snapshot outages stay inside the context panel and can be retried", async ({ page }) => {
  let failing = true;
  await page.route("**/api/context/snapshot", (route) => failing
    ? route.fulfill({ status: 503, json: { detail: "Snapshot unavailable" } })
    : route.fulfill({ json: { status: { armed: false, continuous: false }, snapshot } }));
  await page.goto("/webui/context");
  await expect(page.getByRole("alert")).toContainText("Snapshot unavailable");
  await expect(page.getByRole("heading", { name: "Context Management", exact: true })).toBeVisible();
  failing = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByRole("region", { name: "Context window" })).toBeVisible();
});
