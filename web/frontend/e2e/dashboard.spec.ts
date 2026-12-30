import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "./fixtures";
import type { Page } from "@playwright/test";
import type { DelegationHistoryItem, LogEntry } from "../src/lib/types";

const logEntry = (seq: number, message = `Message ${seq}`, level = "INFO"): LogEntry => ({
  seq, message, level, tag: seq % 2 ? "mind" : "tools", time: "12:00:00", timestamp: 1791604800 + seq,
});

async function logStream(page: Page, entries: LogEntry[]) {
  await page.addInitScript((initial) => {
    const Native = window.EventSource;
    Object.defineProperty(window, "EventSource", { value: function (url: string, options?: EventSourceInit) {
      const parsed = new URL(url, location.href);
      if (parsed.pathname !== "/api/status/logs/stream") return new Native(url, options);
      const debug = parsed.searchParams.get("debug") === "true";
      const limit = Number(parsed.searchParams.get("limit"));
      const accepts = (entry: LogEntry) => debug || ["WARNING", "ERROR", "CRITICAL"].includes(entry.level);
      const source = Object.assign(new EventTarget(), {
        onerror: null as ((event: Event) => void) | null,
        close: () => window.removeEventListener("test:log-frame", receive),
      });
      function receive(event: Event) {
        const frame = (event as CustomEvent<
          { type: "log"; data: LogEntry } | { type: "snapshot"; data: { logs: LogEntry[] } } | { type: "error"; data?: never }
        >).detail;
        if (frame.type === "log" && !accepts(frame.data)) return;
        if (frame.type === "error") source.onerror?.(new Event("error"));
        else source.dispatchEvent(new MessageEvent(frame.type, { data: JSON.stringify(frame.data) }));
      }
      window.addEventListener("test:log-frame", receive);
      queueMicrotask(() => source.dispatchEvent(new MessageEvent("snapshot", { data: JSON.stringify({ logs: initial.filter(accepts).slice(-limit) }) })));
      return source;
    } });
  }, entries);
}

test("a delayed direct message overrides idle until the inbox drains", async ({ page }) => {
  let queued = true;
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: true, status: {
    mind_phase: "idle", queue_size: 0, pending_sessions: queued ? 1 : 0, oldest_direct_wait_seconds: queued ? 48 : 0,
  } } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: {
    pending_messages: queued ? [{ scope: "user_qq:test", adapter_key: "qq", preview: "Please check delivery" }] : [],
    general_tasks: [],
  } }));
  await page.goto("/webui/dashboard");
  const phase = page.locator(".overview-status h2");
  await expect(phase).toHaveText("Message queued");
  await expect(page.locator(".overview-pending")).toContainText("Please check delivery");
  await expect(page.getByText("Longest direct wait · 48s")).toBeVisible();
  const warning = page.getByRole("link", { name: /mention has been waiting for 48s/ });
  await expect(warning).toBeVisible();
  await expect(page.getByText("All systems normal, no issues found")).toHaveCount(0);
  queued = false;
  await expect(phase).toHaveText("Idle", { timeout: 8000 });
  await expect(warning).toHaveCount(0);
  await expect(page.locator(".overview-pending")).toContainText("No conversations waiting");
});

test("the conversation inbox separates active work, seen notifications and other tasks", async ({ page }) => {
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: true, status: {
    mind_phase: "tool_executing", queue_size: 0, pending_sessions: 3, oldest_direct_wait_seconds: 325, inbox_at: 10,
  } } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: {
    inbox_at: 11,
    attention: [
      { scope: "reflect:work", state: "paused", elapsed_seconds: 331, selected: [] },
      { scope: "user_webui:main", state: "active", elapsed_seconds: 5, selected: ["user_qq:next"] },
    ],
    pending_messages: [
      { scope: "user_qq:later", adapter_key: "qq", preview: "Review the notes later", state: "deferred", kind: "direct", waiting_seconds: 325, direct_count: 1 },
      { scope: "group_qq:team", adapter_key: "qq", preview: "Follow up on the report", state: "seen", kind: "mention", waiting_seconds: 79, first_shown_seconds: 6, direct_count: 2 },
      { scope: "user_qq:next", adapter_key: "qq", preview: "Selected question", state: "seen", kind: "direct", waiting_seconds: 13, direct_count: 1 },
    ],
    general_tasks: [{ scope: "system", type: "review", preview: "Check an operation" }],
  } }));
  await page.goto("/webui/dashboard");
  const panel = page.locator(".overview-inbox");
  for (const text of ["In progress", "Paused", "Up next", "Shown", "First shown after 6s", "Later", "Other work"]) {
    await expect(panel.getByText(text, { exact: true })).toBeVisible();
  }
  await expect(page.getByRole("link", { name: /mention has been waiting/ })).toHaveCount(0);
  expect(await panel.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
});

test("overview prioritizes delegations and makes nested history traceable", async ({ page }, info) => {
  const now = 1791604800;
  let phase = "tool_executing";
  const items: DelegationHistoryItem[] = Array.from({ length: 20 }, (_, i) => ({
    delegation_id: `task-${i}`, goal: `Review deployment ${i}: verify the long-running task, inspect tool failures, and report the complete result with its source and execution time.`, scope: "group_qq:42", adapter_key: "qq", model: "review-model",
    status: i % 4 === 0 ? "failed" : "success", started_at: now - 200 - i * 100, finished_at: now - i * 100, duration_seconds: 20 + i * 7,
    parent_id: i === 0 ? "parent-review" : "", depth: i === 0 ? 2 : 0, summary: i === 0 ? "Connection timed out after retries" : "Review completed",
    usage: { turns: 3, input_tokens: 4500, output_tokens: 200 },
  }));
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: true, status: { uptime: 1200, mind_phase: phase, message_count: 48 } } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: { tool_recall: [{ name: "read_file", count: 83 }, { name: "recall", count: 25 }], discovered_tools: ["inspect_workspace"], tag_activated_tools: ["recognize_image"], short_term_memory_count: 2, short_term_memory_max: 10, pending_messages: [], general_tasks: [] } }));
  await page.route("**/api/status/components", (route) => route.fulfill({ json: { structured: { ready: true, tools: { enabled: 123, total: 140, by_source: { core: 80, entity: 60 } }, llm: { impl: "LLMClient", model: "review-model" } } } }));
  await page.route("**/api/mcp/", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/status/services", (route) => route.fulfill({ json: { services: [] } }));
  await page.route("**/api/status/startup", (route) => route.fulfill({ json: { timeline: [] } }));
  await page.route("**/api/status/events", (route) => route.fulfill({ json: { stats: {} } }));
  await page.route("**/api/delegations/history*", (route) => route.fulfill({ json: { items } }));
  await page.route("**/api/delegations/task-0/progress*", (route) => route.fulfill({ json: { delegation_id: "task-0", running: false, truncated: false, lines: ["[12:00:00] Tool started", "[12:00:20] Connection timed out"] } }));
  const requests: string[] = [];
  page.on("request", (request) => requests.push(new URL(request.url()).pathname));
  await page.goto("/webui/dashboard");
  await expect(page.locator(".delegation-history-row")).toHaveCount(6);
  await expect(page.locator('.overview-phase-track [data-active="true"]')).toContainText("Execute");
  phase = "introspecting";
  await expect(page.locator('.overview-phase-track [data-active="true"]')).toContainText("Think", { timeout: 10000 });
  await expect(page.getByRole("group", { name: "Execution durations" }).getByRole("button")).toHaveCount(20);
  expect(requests).not.toContain("/api/tools/");
  expect(requests).not.toContain("/api/status/services");
  await page.getByRole("button", { name: "Issues only", exact: false }).click();
  await expect(page.locator(".delegation-history-row")).toHaveCount(5);
  await page.locator(".delegation-history-row").filter({ hasText: "Review deployment 0" }).click();
  const drawer = page.getByRole("dialog", { name: "Execution details" });
  await expect(drawer.getByText("parent-review", { exact: true })).toBeVisible();
  await expect(drawer.getByText("Connection timed out after retries")).toBeVisible();
  await expect(drawer.getByText("Failed", { exact: true })).toBeVisible();
  await expect(drawer.getByText("3 turns · 4.7k tokens")).toBeVisible();
  await drawer.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Issues only", exact: false }).click();
  await page.getByRole("button", { name: "Show 14 more" }).click();
  await expect(page.locator(".delegation-history-row")).toHaveCount(13);
  const layout = await page.locator(".overview-layout").boundingBox();
  const delegations = await page.locator(".delegation-panel").boundingBox();
  const inbox = await page.locator(".overview-inbox").boundingBox();
  const details = await page.locator(".overview-details").boundingBox();
  expect(Math.abs(delegations!.width - layout!.width)).toBeLessThan(2);
  expect(Math.abs(inbox!.width - layout!.width)).toBeLessThan(2);
  expect(delegations!.y - inbox!.y - inbox!.height).toBeLessThanOrEqual(21);
  expect(details!.y - delegations!.y - delegations!.height).toBeLessThanOrEqual(21);
  await page.screenshot({ path: info.outputPath("overview-long-history.png"), fullPage: true });
  await page.getByRole("button", { name: /System details/ }).click();
  await expect(page.getByRole("heading", { name: "System Services", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Component Info", exact: true })).toBeVisible();
  await page.locator(".overview-tool-details summary").click();
  await expect(page.locator(".overview-tool-details")).toContainText("inspect_workspace");
  await expect(page.locator(".overview-tool-details")).toContainText("recognize_image");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include("main").analyze();
  expect(accessibility.violations.filter((item) => ["serious", "critical"].includes(item.impact ?? ""))).toEqual([]);
  await page.screenshot({ path: info.outputPath("dashboard.png") });
});

test("partial outages preserve actionable alerts and distinguish missing metrics from zero", async ({ page }) => {
  let mcpAvailable = false;
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: false } }));
  await page.route("**/api/status/components", (route) => route.fulfill({ status: 503, json: { detail: "Components offline" } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: {} }));
  await page.route("**/api/mcp/", (route) => route.fulfill(mcpAvailable ? { json: [] } : { status: 503, json: { detail: "MCP offline" } }));
  await page.route("**/api/status/logs?**", (route) => route.fulfill({ json: { logs: [logEntry(1, "Worker queue delayed", "WARNING")] } }));
  await page.goto("/webui/dashboard");
  await expect(page.getByText("Components offline")).toBeVisible();
  await expect(page.locator(".overview-status h2")).toHaveText("—");
  await expect(page.locator(".dashboard-metrics strong")).toHaveText(["—", "—", "—", "—"]);
  await expect(page.locator(".overview-pending")).toHaveText("Unavailable");
  const inbox = page.locator(".overview-inbox");
  await expect(inbox.getByText("MCP offline")).toBeVisible();
  await expect(inbox.getByRole("link", { name: /Worker queue delayed/ })).toBeVisible();
  await expect(inbox.getByText("Agent is not ready")).toBeVisible();
  mcpAvailable = true;
  await inbox.getByRole("button", { name: "Retry" }).click();
  await expect(inbox.getByText("MCP offline")).toHaveCount(0);
  await expect(inbox.getByRole("link", { name: /Worker queue delayed/ })).toBeVisible();
});

test("logs preserve full messages, filter by source and retain data when clearing fails", async ({ page }, info) => {
  const message = "Tool output\n" + "A long diagnostic line. ".repeat(40) + "\nTRACE-END";
  await logStream(page, [logEntry(1, "Ready"), logEntry(2, message, "ERROR"), logEntry(3, "Queued")]);
  await page.route("**/api/status/logs/clear", (route) => route.fulfill({ status: 503, json: { detail: "Storage unavailable" } }));
  await page.goto("/webui/dashboard?tab=logs");
  await expect(page.locator(".log-row")).toHaveCount(1);
  await page.getByRole("button", { name: "Debug mode", exact: true }).click();
  await expect(page.locator(".log-row")).toHaveCount(3);
  const footer = await page.locator(".logs-console-footer").boundingBox();
  const main = await page.locator("main").boundingBox();
  expect(footer!.y + footer!.height).toBeLessThanOrEqual(main!.y + main!.height);
  const error = page.locator('.log-row[data-level="ERROR"]');
  await expect(error).not.toContainText("TRACE-END");
  await error.getByRole("button", { name: "Show full message" }).click();
  await expect(error).toContainText("TRACE-END");
  await page.getByRole("textbox", { name: /Search keyword/ }).fill("TRACE-END");
  await expect(page.locator(".log-row")).toHaveCount(1);
  await expect(page.locator("mark")).toHaveText("TRACE-END");
  await page.getByRole("button", { name: "Clear search" }).click();
  await error.getByRole("button", { name: "tools", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "All Tags" })).toHaveValue("tools");
  await expect(page.locator(".log-row")).toHaveCount(1);
  await page.getByRole("combobox", { name: "All Tags" }).selectOption("");
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Clear", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Storage unavailable");
  await expect(page.locator(".log-row")).toHaveCount(3);
  await page.getByRole("dialog").getByRole("button", { name: "Cancel", exact: true }).click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include("main").analyze();
  expect(accessibility.violations.filter((item) => ["serious", "critical"].includes(item.impact ?? ""))).toEqual([]);
  await page.screenshot({ path: info.outputPath("logs.png") });
});

test("paused logs retain a bounded burst and show connection recovery", async ({ page }, info) => {
  await logStream(page, [logEntry(1, "Ready", "WARNING")]);
  await page.goto("/webui/dashboard?tab=logs");
  await expect(page.locator(".log-row")).toHaveCount(1);
  await page.getByRole("button", { name: "Pause", exact: true }).click();
  const burst = Array.from({ length: 2100 }, (_, index) => logEntry(index + 2, undefined, "WARNING"));
  await page.evaluate((entries) => entries.forEach((data) => window.dispatchEvent(new CustomEvent("test:log-frame", { detail: { type: "log", data } }))), burst);
  await expect(page.getByRole("button", { name: /Resume.*200/ })).toBeVisible();
  await expect(page.locator(".log-row")).toHaveCount(1);
  await page.getByRole("button", { name: /Resume/ }).click();
  await expect(page.locator(".logs-scroll [role=listitem]").first()).toHaveAttribute("aria-setsize", "200");
  await expect.poll(() => page.locator(".log-row").count()).toBeLessThan(60);
  await expect(page.locator(".log-row").last()).toHaveAttribute("data-seq", "2101");
  await info.attach("log-window", { contentType: "application/json", body: JSON.stringify({ events: burst.length, buffered: 200, mounted: await page.locator(".log-row").count() }) });
  await page.locator(".logs-scroll").evaluate(el => el.scrollTo(0, 0));
  await expect(page.locator(".log-row").first()).toHaveAttribute("data-seq", "1902");
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test:log-frame", { detail: { type: "error" } })));
  await expect(page.getByText("Log connection lost. Reconnecting automatically.")).toBeVisible();
  await page.evaluate((entries) => window.dispatchEvent(new CustomEvent("test:log-frame", { detail: { type: "snapshot", data: { logs: entries } } })), [logEntry(2101, undefined, "WARNING"), logEntry(2102, undefined, "ERROR")]);
  await expect(page.locator(".log-row")).toHaveCount(2);
  await expect(page.getByText("Log connection lost. Reconnecting automatically.")).toHaveCount(0);
});

test("logs default to a small warning window and verbose subscription is opt-in", async ({ page }) => {
  const levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
  await logStream(page, Array.from({ length: 1000 }, (_, i) => logEntry(i + 1, undefined, levels[i % levels.length])));
  await page.goto("/webui/dashboard?tab=logs");
  await expect(page.locator(".logs-scroll [role=listitem]").first()).toHaveAttribute("aria-setsize", "200");
  await expect.poll(() => page.locator(".log-row").count()).toBeLessThan(60);
  await expect(page.locator('.log-row:is([data-level="INFO"], [data-level="DEBUG"])')).toHaveCount(0);
  await expect(page.locator('.log-row[data-level="CRITICAL"]').last()).toHaveAttribute("data-seq", "1000");
  const debug = page.getByRole("button", { name: "Debug mode", exact: true });
  await debug.click();
  await expect(debug).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator('.logs-levels [data-level="INFO"] span')).toHaveText("40");
  await expect(page.locator('.log-row[data-level="INFO"]').first()).toBeVisible();
  await expect(page.locator('.logs-levels [data-level="DEBUG"] span')).toHaveText("40");
  await expect(page.locator('.log-row[data-level="DEBUG"]').first()).toBeVisible();
  await debug.click();
  await expect(debug).toHaveAttribute("aria-pressed", "false");
  await expect(page.locator(".logs-scroll [role=listitem]").first()).toHaveAttribute("aria-setsize", "200");
  await expect.poll(() => page.locator(".log-row").count()).toBeLessThan(60);
  await expect(page.locator('.log-row:is([data-level="INFO"], [data-level="DEBUG"])')).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test:log-frame", {
    detail: { type: "log", data: { seq: 1001, level: "INFO", message: "Hidden verbose entry" } },
  })));
  await expect(page.locator(".logs-console-footer")).toContainText("Warnings and errors only");
  await expect(page.locator(".log-row").last()).toHaveAttribute("data-seq", "1000");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
