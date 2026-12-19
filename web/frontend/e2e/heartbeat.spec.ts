import { test, expect, task } from "./fixtures";
import type { HeartbeatConfig, HeartbeatConfigView, HeartbeatUpdate } from "../src/lib/types";

test("heartbeat preserves a zero-temperature draft, retries and saves only the edited field", async ({ page }) => {
  const config: HeartbeatConfig = { enabled: true, interval_seconds: 600, analysis_temperature: 0.7, min_conversations_for_analysis: 3, task_schedules: [] };
  const writes: Partial<HeartbeatConfig>[] = [];
  await page.route("**/api/config/heartbeat", (route) => {
    if (route.request().method() !== "PUT") return route.fulfill({ json: config });
    const patch: Partial<HeartbeatConfig> = route.request().postDataJSON();
    writes.push(patch);
    if (writes.length === 1) return route.fulfill({ status: 503, json: { detail: "Save offline" } });
    Object.assign(config, patch);
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/heartbeat?tab=config");
  const temperature = page.getByRole("spinbutton", { name: "Analysis Temperature" });
  const save = page.getByRole("button", { name: "Save Config" });
  await temperature.fill("");
  await save.click();
  expect(writes).toHaveLength(0);
  await temperature.fill("0");
  await page.getByRole("tab").first().click();
  await page.getByRole("button", { name: "Keep editing" }).click();
  await expect(temperature).toHaveValue("0");
  await save.click();
  await expect(page.getByRole("alert")).toHaveText("Save offline");
  await expect(temperature).toHaveValue("0");
  await save.click();
  await expect(save).toBeDisabled();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(writes).toEqual([{ analysis_temperature: 0 }, { analysis_temperature: 0 }]);
});

test("heartbeat retries applying a saved configuration after navigating back to the page", async ({ page }) => {
  const config: HeartbeatConfigView = { enabled: true, interval_seconds: 600, analysis_temperature: 0.7,
    min_conversations_for_analysis: 3, task_schedules: [], reload_pending: false };
  const changes: Partial<HeartbeatConfig>[] = [];
  let reloads = 0;
  await page.route("**/api/config/heartbeat", (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: config });
    expect(route.request().method()).toBe("PUT");
    const patch: Partial<HeartbeatConfig> = route.request().postDataJSON();
    changes.push(patch);
    Object.assign(config, patch, { reload_pending: true });
    return route.fulfill({ json: { status: "saved_reload_pending", config } });
  });
  await page.route("**/api/config/heartbeat/reload", (route) => {
    expect(route.request().method()).toBe("POST");
    if (++reloads === 1) return route.fulfill({ status: 503, json: { detail: "Scheduler busy" } });
    config.reload_pending = false;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/heartbeat?tab=config");
  const save = page.getByRole("button", { name: "Save Config" });
  const retry = page.getByRole("button", { name: "Retry applying configuration" });
  await page.getByRole("spinbutton", { name: "Analysis Temperature" }).fill("0");
  await save.click();
  await expect(retry).toBeVisible();
  await expect(save).toBeDisabled();
  await page.reload();
  await expect(page.getByRole("spinbutton", { name: "Analysis Temperature" })).toHaveValue("0");
  await retry.click();
  await expect(page.getByRole("alert")).toHaveText("Scheduler busy");
  await retry.click();
  await expect(retry).toHaveCount(0);
  await expect(save).toBeDisabled();
  expect(changes).toEqual([{ analysis_temperature: 0 }]);
  expect(reloads).toBe(2);
});

test("task history keeps uncertain progress distinct from successful work", async ({ page }) => {
  const record = { started_at: 1720000000, duration_ms: 4200, status: "incomplete", trigger: "scheduled",
    preview: "File written, verification still pending", error: "Execution budget exhausted" };
  await page.route("**/api/config/tasks", route => route.fulfill({ json: [{ ...task, last_run: record }] }));
  await page.route("**/api/config/tasks/daily-review/history", route => route.fulfill({ json: [record] }));
  await page.goto("/webui/tasks");
  await expect(page.getByText("Incomplete, verify before continuing", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Daily review/ }).click();
  await expect(page.getByText("Execution History", { exact: true })).toBeVisible();
  await expect(page.getByText(record.preview, { exact: true })).toBeVisible();
  await expect(page.getByText(record.error, { exact: true })).toBeVisible();
  await expect(page.getByText("Incomplete, verify before continuing", { exact: true })).toHaveCount(2);
});

test("heartbeat reads the canonical memory path and recovers a local log error", async ({ page }) => {
  await page.route("**/api/status/", (route) => route.fulfill({ json: {
    ready: true, status: { status: "running", uptime: 3661.4, mind_phase: "idle" },
  } }));
  await page.route("**/api/config/heartbeat/status", (route) => route.fulfill({ json: {
    enabled: true, total_ticks: 4, interval_seconds: 300, schedules: [],
  } }));
  let failed = true;
  const paths: string[] = [];
  await page.route("**/api/memory/files/content*", (route) => {
    paths.push(new URL(route.request().url()).searchParams.get("path") ?? "");
    return route.fulfill(failed
      ? { status: 500, json: { detail: "Log temporarily unavailable" } }
      : { json: { content: "### Heartbeat recovered\n- Completed read-only inspection" } });
  });
  await page.goto("/webui/heartbeat");
  await expect(page.getByText("Log temporarily unavailable")).toBeVisible();
  await expect(page.getByRole("button", { name: "Manual Tick" })).toBeEnabled();
  await expect(page.getByText("1h 1m", { exact: true })).toBeVisible();
  failed = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByText("Completed read-only inspection", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByRole("button", { name: "Refresh", exact: true })).toBeEnabled();
  expect(paths.length).toBeGreaterThanOrEqual(2);
  expect(paths.every((path) => path === "memory/heartbeat.md")).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("heartbeat does not offer execution before the runtime is ready", async ({ page }) => {
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: false } }));
  await page.route("**/api/config/heartbeat/status", (route) => route.fulfill({ json: {
    enabled: false, total_ticks: 0, schedules: [],
  } }));
  await page.goto("/webui/heartbeat");
  await expect(page.getByRole("button", { name: "Manual Tick" })).toBeDisabled();
  await expect(page.getByText("Stopped", { exact: true })).toBeVisible();
  await expect(page.getByText("Research notes", { exact: true })).toBeVisible();
});

test("schedule cards keep frequency edits across the directory and submit the original revision", async ({ page }, info) => {
  const original = { task_name: task.name, mode: "heartbeat" as const, every_n_beats: 10 };
  const config: HeartbeatConfig = { enabled: true, interval_seconds: 300, analysis_temperature: 0.7,
    min_conversations_for_analysis: 3, task_schedules: [{ ...original, beat_count: 7 }] };
  let patch: HeartbeatUpdate | undefined;
  await page.route("**/api/config/heartbeat", async route => {
    if (route.request().method() === "PUT") {
      patch = route.request().postDataJSON() as HeartbeatUpdate;
      config.task_schedules = patch.task_schedules ?? [];
    }
    await route.fulfill({ json: route.request().method() === "GET" ? config : { config } });
  });
  await page.goto("/webui/heartbeat?tab=config");
  const card = page.getByRole("button", { name: /Daily review Summarize/ });
  await expect(card).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Trigger mode" })).toHaveCount(0);
  await card.click();
  const beats = page.getByRole("spinbutton", { name: "beats", exact: true });
  await beats.fill("");
  const save = page.getByRole("button", { name: "Save Config" });
  await expect(save).toBeDisabled();
  await beats.fill("3");
  await page.getByRole("button", { name: "Reset counter" }).click();
  await page.getByRole("button", { name: "All schedules" }).click();
  await card.click();
  await expect(beats).toHaveValue("3");
  await expect(page.getByRole("spinbutton", { name: "Analysis Temperature" })).toHaveCount(0);
  await page.locator(".resource-detail").evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished)));
  await expect(page.getByRole("button", { name: "Reset counter" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("schedule-editor.png") });
  await save.click();
  await expect(save).toBeDisabled();
  expect(patch).toMatchObject({ base_task_schedules: [original], task_schedules: [{ ...original, every_n_beats: 3 }], reset_schedule_counters: [task.name] });
  expect(patch?.task_schedules?.[0]).not.toHaveProperty("beat_count");
  await beats.fill("");
  await page.getByRole("combobox", { name: "Trigger mode" }).selectOption("manual");
  await save.click();
  await expect(save).toBeDisabled();
  expect(patch?.task_schedules).toEqual([{ task_name: task.name, mode: "manual" }]);
});

test("large task directories keep the current page and focus after reading a result", async ({ page }) => {
  const entries = Array.from({ length: 48 }, (_, index) => ({ ...task, name: "batch-" + index, display_name: "Batch " + index }));
  await page.route("**/api/config/tasks", route => route.fulfill({ json: [...entries, task] }));
  await page.goto("/webui/tasks");
  const cards = page.locator(".resource-card");
  await expect(cards).toHaveCount(24);
  const next = page.getByRole("button", { name: "Next", exact: true });
  await next.click();
  await expect(cards.first()).toContainText("Batch 24");
  await next.click();
  const review = page.getByRole("button", { name: /Daily review Summarize/ });
  await review.click();
  await expect(page.locator(".resource-detail")).toBeVisible();
  await page.goBack();
  await expect(review).toBeFocused();
  const input = page.getByRole("searchbox");
  await input.fill("batch");
  await expect(cards.first()).toContainText("Batch 0");
  await input.fill("batch-45");
  await expect(cards).toHaveCount(1);
  await expect(cards.first()).toContainText("Batch 45");
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(input).toBeFocused();
  await expect(cards).toHaveCount(24);
});
