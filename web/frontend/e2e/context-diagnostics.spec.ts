import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "./fixtures";
import type { ConversationDiagnostics, DiagnosticRun } from "../src/lib/types";

test("diagnostics keep scopes, receipts and unknown cache distinct", async ({ page }, info) => {
  const runs: DiagnosticRun[] = [
    { id: "web-run", scope: "user_webui:me#a", origin_scope: "user_webui:me#a", parent_id: "", kind: "conversation", trigger: "chat",
      label: "Inspect local search startup", status: "running", started_at: 1000, duration_ms: 12000, step_count: 2, omitted_steps: 0,
      timing_ms: { queued: 20, started: 200, recall: 210, recalled: 520, ready: 600, model: 680, first_output: 1480 },
      live_checkpoint: { name: "first_output", elapsed_ms: 10720 },
      steps: [
        { id: "model", kind: "model", name: "test-model", status: "completed", started_at: 1000, duration_ms: 9000, ttft_ms: 800,
          cache_request: { phase: "follow_up", attempts: 2, protocol: "responses", tool_change: "stable",
            previous_tools: 15, tool_count: 15, shared_tools: 15, gap_ms: 120,
            first_attempt: { protocol: "responses", tool_change: "append",
              previous_tools: 14, tool_count: 15, shared_tools: 14, gap_ms: 1000, changed_fields: ["tool_choice"] } },
          request_id: "request-a", usage: { total_input_tokens: 10000, completion_tokens: 300, cache_read_input_tokens: 9500, cache_observable: true }, preview: "Generated text, not sent" },
        { id: "tool", kind: "tool", name: "retrieval_services", status: "running", started_at: 1009, duration_ms: 3000, request_id: "request-a", arguments: '{"action":"status"}' },
      ], active_steps: [] },
    { id: "qq-run", scope: "user_qq:other", origin_scope: "user_qq:other", parent_id: "", kind: "conversation", trigger: "chat",
      label: "Check delivery", status: "completed", started_at: 990, duration_ms: 1000, step_count: 2, omitted_steps: 0,
      steps: [
        { id: "unknown-model", kind: "model", name: "no-usage-model", status: "completed", started_at: 990, duration_ms: 800, request_id: "request-b", usage: {} },
        { id: "sent", kind: "tool", name: "send_message", status: "completed", started_at: 991, duration_ms: 20, request_id: "request-b",
          delivery: { mode: "channel", status: "sent", scope: "user_qq:other" }, preview: "Delivered response" },
      ], active_steps: [] },
  ];
  await page.route("**/api/context/recent?**", (route) => {
    const scope = new URL(route.request().url()).searchParams.get("scope");
    const data: ConversationDiagnostics = {
      epoch: "one", observed_at: 1012, collecting: true, current_turn_id: "", retention: { runs: 40, steps_per_run: 80, evicted_runs: 0 },
      reply_latency_ms: scope ? undefined : {
        capacity: 100, turns: 24, phases: {
          ingress: { count: 24, p50: 18, p95: 81, max: 121 },
          queue: { count: 24, p50: 340, p95: 3030, max: 30430 },
          before_recall: { count: 24, p50: 8, p95: 22, max: 24 },
          recall: { count: 24, p50: 232, p95: 562, max: 817 },
          preparation: { count: 24, p50: 196, p95: 346, max: 590 },
          first_output: { count: 22, p50: 1640, p95: 3470, max: 5312 },
          after_output: { count: 18, p50: 904, max: 78000 },
          delivery: { count: 18, p50: 3100, max: 96004 },
        },
      },
      matching_runs: 2, active_run_ids: ["web-run"], runs: scope ? runs.filter((run) => run.scope === scope) : runs, scopes: runs.map((run) => run.scope),
      conversations: [{ scope: scope || "user_webui:me#a", loaded: true, messages: [{ id: "12", role: "user", ts: 1000, preview: "Latest question", truncated: false }] }], notes: [],
    };
    return route.fulfill({ json: data });
  });
  await page.goto("/webui/context?tab=diagnostics");
  await expect(page.getByText("Inspect local search startup", { exact: true })).toBeVisible();
  await page.getByRole("checkbox", { name: "Auto refresh" }).uncheck();
  await expect(page.getByText("10.7s since “First output”")).toBeVisible();
  const table = page.getByRole("table", { name: "Reply latency" });
  await expect(table).not.toBeVisible();
  await page.getByText("Reply latency", { exact: true }).click();
  await expect(table.getByRole("row", { name: /In queue/ })).toContainText("3.0s");
  await expect(table.getByRole("row", { name: /Receipt to first delivery/ })).toContainText("—");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("reply-timing.png"), fullPage: true });
  await page.getByText("Reply latency", { exact: true }).click();
  await expect(page.getByText("Generated text, not sent", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: /test-model/ }).click();
  const detail = page.getByRole("dialog");
  await expect(detail.getByText("95%", { exact: true })).toBeVisible();
  await expect(detail.getByText("Tools appended", { exact: true })).toBeVisible();
  await expect(detail.getByText("Tool definitions unchanged", { exact: true })).toBeVisible();
  await expect(detail.getByText("First attempt compared with the last successful call")).toBeVisible();
  await expect(detail.getByText("Final attempt compared with the previous attempt")).toBeVisible();
  await expect(detail.getByText("14 matching tools at the start", { exact: true })).toBeVisible();
  await expect(detail.getByText("Changed parameters include tool choice", { exact: true })).toBeVisible();
  await expect(detail.getByText("800ms", { exact: true })).toBeVisible();
  await expect(detail.getByText("Generated text, not sent", { exact: true })).toBeVisible();
  await detail.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByLabel("Conversation scope").selectOption("user_qq:other");
  await expect(page.getByText("Inspect local search startup", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Reply latency", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: /no-usage-model/ }).click();
  await expect(detail.getByText("—", { exact: true })).toHaveCount(4);
  await detail.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: /send_message/ }).click();
  await expect(detail.getByText("Delivery receipt · Sent · user_qq:other", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("diagnostic-detail.png") });
  await detail.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByLabel("Conversation scope").selectOption("");
  await expect(detail).not.toBeVisible();
  await expect(page.getByText("Inspect local search startup", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("diagnostics.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("unobserved delivery stays unknown on the compact Chinese timing panel", async ({ page }, info) => {
  await page.addInitScript(() => { localStorage.setItem("i18nextLng", "zh"); localStorage.setItem("theme", "dark"); });
  if (info.project.name === "mobile") await page.setViewportSize({ width: 360, height: 800 });
  await page.route("**/api/context/recent?**", (route) => route.fulfill({ json: {
    epoch: "one", observed_at: 1012, collecting: true, current_turn_id: "", retention: { runs: 40, steps_per_run: 80, evicted_runs: 0 },
    matching_runs: 0, active_run_ids: [], runs: [], scopes: [], conversations: [], notes: [],
    reply_latency_ms: { capacity: 100, turns: 2, phases: {
      queue: { count: 2, p50: 340, max: 400 },
      first_output: { count: 1, p50: 122000, max: 122000 },
    } },
  } satisfies ConversationDiagnostics }));
  await page.goto("/webui/context?tab=diagnostics");
  await page.getByText("回复耗时", { exact: true }).click();
  await expect(page.getByText("同会话确认投递 0 / 2 轮")).toBeVisible();
  const table = page.getByRole("table", { name: "回复耗时" });
  await expect(table.getByRole("row", { name: /派发到首个输出/ })).toContainText("2m02s");
  await expect(table.getByText("接收到首次投递")).toHaveCount(0);
  const axe = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(axe.violations.map((v) => [v.id, v.nodes.map((n) => n.failureSummary)])).toEqual([]);
  expect(await table.evaluate((element) => element.getBoundingClientRect().right <= innerWidth)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("reply-timing-zh.png") });
});
