import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "./fixtures";
import type { CogneeSettingField } from "../src/lib/types";

test("Cognee exposes individual failures on demand and confirms only the selected write", async ({ page }, info) => {
  const revision = "1798001000123456789";
  const items = [
    { queue_id: 41, entry_id: 913, entry_kind: "memory", operation: "upsert", reason: "policy",
      reference: "mem:913", status: "failed", attempts: 1, revision, actions: ["retry", "skip"] },
    { queue_id: 52, entry_id: 20, entry_kind: "graph_node", operation: "delete", reason: "timeout",
      reference: "anelf-ref:entity/topic%3Ablue", status: "failed", attempts: 5, revision, actions: ["retry"] },
  ];
  let reads = 0;
  const writes: unknown[] = [];
  await page.route("**/api/memory/cognee/status", route => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true },
    sync: { enabled: false, running: false, pending: 0, processing: 0, failed: items.length, synced: 302 },
  } }));
  await page.route("**/api/memory/cognee/issues?*", route => {
    reads++;
    return route.fulfill({ json: { items, next_after: null } });
  });
  await page.route("**/api/memory/cognee/issues/*", route => {
    const id = Number(route.request().url().split("/").pop());
    const body = route.request().postDataJSON();
    writes.push({ id, ...body });
    items.splice(items.findIndex(item => item.queue_id === id), 1);
    return route.fulfill({ json: { queue_id: id, status: body.action === "skip" ? "skipped" : "queued" } });
  });
  await page.goto("/webui/memory?tab=cognee");
  const toggle = page.getByRole("button", { name: "Sync issues (2)" });
  await expect(toggle).toBeVisible();
  expect(reads).toBe(0);
  await toggle.click();
  await expect(page.getByText(/The model declined/)).toBeVisible();
  const source = page.getByRole("link", { name: /Review Memory #913/ });
  await expect(source).toHaveAttribute("href", "/webui/memory?tab=ltm&memory=913");
  await expect(source).toHaveAttribute("target", "_blank");
  await expect(page.getByRole("link", { name: /Review Graph node #20/ }))
    .toHaveAttribute("href", "/webui/memory?tab=ltm&reference=anelf-ref%3Aentity%2Ftopic%253Ablue");
  const skip = page.getByRole("button", { name: "Skip this sync" });
  await expect(skip).toHaveCount(1);
  await skip.scrollIntoViewIfNeeded();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("cognee-issues.png"), animations: "disabled" });
  await skip.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("queue #41");
  await expect(dialog.getByRole("link", { name: /Review Memory #913/ })).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  expect(writes).toHaveLength(0);
  await skip.click();
  await dialog.getByRole("button", { name: "Skip this sync" }).click();
  await expect(page.getByText(/Skipped this write for queue #41/)).toBeVisible();
  await expect(page.getByText("Memory #913", { exact: false })).toHaveCount(0);
  await page.getByRole("button", { name: "Retry item" }).click();
  await expect(page.getByText(/Queue #52 is queued again/)).toBeVisible();
  expect(writes).toEqual([{ id: 41, revision, action: "skip" }, { id: 52, revision, action: "retry" }]);
});

test("Cognee blocks a stale confirmation after another client handles the write", async ({ page }, info) => {
  await page.addInitScript(() => { localStorage.setItem("i18nextLng", "zh"); localStorage.setItem("theme", "dark"); });
  if (info.project.name === "mobile") await page.setViewportSize({ width: 360, height: 780 });
  const item = { queue_id: 41, entry_id: 913, entry_kind: "memory", operation: "upsert", reason: "policy",
    reference: "mem:913", status: "failed", attempts: 1, revision: "1798001000123456789", actions: ["retry", "skip"] };
  const writes: unknown[] = [];
  await page.route("**/api/memory/cognee/status", route => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true },
    sync: { enabled: true, running: true, pending: 0, processing: 0, failed: 1, synced: 302 },
  } }));
  await page.route("**/api/memory/cognee/issues?*", route => route.fulfill({ json: { items: [item], next_after: null } }));
  await page.route("**/api/memory/cognee/issues/41", route => {
    writes.push(route.request().postDataJSON());
    item.revision = "1798001000123456790";
    item.attempts++;
    return route.fulfill({ status: 409, json: { detail: "同步项已变更" } });
  });
  await page.goto("/webui/memory?tab=cognee");
  await page.getByRole("button", { name: "同步异常（1）" }).click();
  await page.getByRole("button", { name: "跳过本次" }).click();
  const dialog = page.getByRole("dialog");
  const confirm = dialog.getByRole("button", { name: "跳过本次" });
  await confirm.click();
  await expect(dialog.getByRole("alert")).toContainText("状态已变化");
  await expect(confirm).toBeDisabled();
  await expect(dialog.getByRole("link", { name: "在新标签页核对记忆 #913" })).toBeVisible();
  expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  const axe = await new AxeBuilder({ page }).include('[role="dialog"]').withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(axe.violations.map(v => [v.id, v.nodes.map(n => n.failureSummary)])).toEqual([]);
  await page.screenshot({ path: info.outputPath("cognee-review-zh.png"), animations: "disabled" });
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(page.getByText("队列 #41 · 已尝试 2 次")).toBeVisible();
  expect(writes).toEqual([{ action: "skip", revision: "1798001000123456789" }]);
});

test("Cognee cleanup progress advances without claiming the index is already committed", async ({ page }, info) => {
  let completed = 186;
  const total = 385;
  await page.route("**/api/memory/cognee/status", route => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true, version: "1.6.5" },
    sync: { enabled: true, running: true, pending: 25, failed: 0, synced: 4406, processing: 25,
      active: { stage: "replace_projection", items: 25, attempt: 2, dataset_name: "relations", started_at: 1000,
        elapsed_seconds: 1800, stage_elapsed_seconds: 600, quiet_seconds: 1, last_change_at: 1400,
        timeout_seconds: 0, pipeline: null, progress_checked_at: 0, progress_error: "",
        cleanup: { total, completed, last_completed_at: 1400 + completed } } },
  } }));
  await page.goto("/webui/memory?tab=cognee");
  const progress = page.getByTestId("cognee-batch-progress");
  await expect(progress).toContainText("186 / 385");
  await expect(progress.getByRole("progressbar")).toHaveAttribute("value", "186");
  await expect(progress.getByRole("status")).toHaveCount(0);
  expect(await progress.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  completed = 220;
  await expect(progress).toContainText("220 / 385", { timeout: 10000 });
  await progress.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("cognee-cleanup-progress.png"), animations: "disabled" });
  completed = total;
  await expect(progress.getByRole("status")).toContainText("awaiting index validation and a safe commit", { timeout: 10000 });
});

test("Cognee maintenance is hidden, explained, confirmed and tracked without holding the page", async ({ page }, info) => {
  let maintenance: { mode: "cleanup" | "compact"; phase: "queued" | "running";
    rounds_completed: number; old_versions_removed: number; bytes_reclaimed: number } | null = null;
  let summary = "";
  const requests: boolean[] = [];
  await page.route("**/api/memory/cognee/status", route => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true },
    sync: { enabled: false, running: false, pending: 10, failed: 0, synced: 30,
      maintenance, last_compact_summary: summary },
  } }));
  await page.route("**/api/memory/cognee/compact?*", route => {
    const prune = new URL(route.request().url()).searchParams.get("prune_only") === "true";
    requests.push(prune);
    maintenance = { mode: prune ? "cleanup" : "compact", phase: "queued",
      rounds_completed: 0, old_versions_removed: 0, bytes_reclaimed: 0 };
    return route.fulfill({ json: { ok: true, scheduled: true } });
  });
  await page.goto("/webui/memory?tab=cognee");
  await expect(page.getByRole("button", { name: "Clean expired versions", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Start a fresh full rebuild", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Index maintenance", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "Index maintenance", exact: true });
  const cleanup = panel.getByRole("button", { name: "Clean expired versions", exact: true });
  await expect(cleanup).toHaveAttribute("title", /without merging fragments/);
  await expect(cleanup).toHaveAccessibleDescription(/Keep current memories/);
  expect(await panel.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("cognee-maintenance.png"), animations: "disabled" });
  await cleanup.click();
  const confirm = page.getByRole("dialog", { name: "Clean expired versions", exact: true });
  await expect(confirm).toContainText("Current memories and native data are retained");
  expect(requests).toEqual([]);
  await confirm.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(confirm).toBeHidden();
  await expect(cleanup).toBeFocused();
  expect(requests).toEqual([]);
  await cleanup.click();
  await confirm.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect.poll(() => requests).toEqual([true]);
  await expect(panel.getByRole("status")).toContainText("waiting for the current batch");
  await expect(cleanup).toBeDisabled();
  await panel.getByRole("button", { name: "Close", exact: true }).click();
  await expect(panel).toBeHidden();
  await expect(page.getByRole("status").filter({ hasText: "Clean expired versions:" })).toContainText("waiting");
  maintenance = { mode: "cleanup", phase: "running", rounds_completed: 2,
    old_versions_removed: 6000, bytes_reclaimed: 1048576 };
  await expect(page.getByRole("status").filter({ hasText: "Clean expired versions:" })).toContainText("running", { timeout: 10000 });
  await expect(page.getByRole("status").filter({ hasText: "Clean expired versions:" })).toContainText("2 rounds completed");
  await expect(page.getByRole("status").filter({ hasText: "Clean expired versions:" })).toContainText("6000 old versions cleaned");
  maintenance = null;
  summary = "Maintenance completed; current data retained";
  await expect(page.getByText(/Maintenance completed; current data retained/)).toBeVisible({ timeout: 10000 });
  await page.getByRole("button", { name: "Index maintenance", exact: true }).click();
  const compact = panel.getByRole("button", { name: "Compact Storage", exact: true });
  await expect(compact).toHaveAttribute("title", /temporary space/);
  await compact.click();
  const compactConfirm = page.getByRole("dialog", { name: "Compact Storage", exact: true });
  await compactConfirm.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect.poll(() => requests).toEqual([true, false]);
});

test("Cognee tests the selected model and mode without saving or showing a stale result", async ({ page }) => {
  const requests: Record<string, unknown>[] = [];
  const changes: string[] = [];
  const common = ["", "json_mode", "markdown_json_mode"];
  const withTools = [...common, "tools"];
  await page.route("**/api/models/priorities", route => route.fulfill({ json: {
    chat: ["model-a", "model-b"].map(id => ({ id, model: id, provider_name: "Test", enabled: true })),
  } }));
  await page.route("**/api/memory/cognee/status", route => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true }, resolved: {}, sync: { running: false },
  } }));
  await page.route("**/api/memory/cognee/config", route => {
    if (route.request().method() !== "GET") changes.push(route.request().method());
    return route.fulfill({ json: {
      chat: { source: "model", model_id: "model-a", instructor_mode: "tools", reasoning_effort: "", extra_args: {} },
      embedding: { source: "auto" },
      options: { chat_providers: ["openai"], embed_providers: [], instructor_modes: [...withTools, "mistral_tools"],
        chat_modes: { auto: withTools, model: { "model-a": withTools, "model-b": common }, custom: {} },
        reasoning_efforts: [""], settings_fields: [] },
    } });
  });
  await page.route("**/api/memory/cognee/test-chat", route => {
    const draft = route.request().postDataJSON();
    requests.push(draft);
    if (draft.model_id === "model-b") return route.fulfill({ status: 502, json: { detail: "Endpoint rejected JSON" } });
    return route.fulfill({ json: { model: "openai/model-a", instructor_mode: draft.instructor_mode,
      node_count: 2, edge_count: 1, elapsed_ms: 2150 } });
  });
  await page.goto("/webui/memory?tab=cognee");
  await page.getByRole("button", { name: "Models and configuration", exact: true }).click();
  const panel = page.getByRole("tabpanel", { name: "Extraction models", exact: true });
  const mode = panel.getByRole("combobox", { name: "Structured output mode" });
  const probe = panel.getByRole("button", { name: "Test extraction" });
  await expect(mode).toHaveValue("tools");
  await expect(mode.locator('option[value="mistral_tools"]')).toHaveCount(0);
  await probe.click();
  await expect(panel.getByText(/openai\/model-a .*Forced tool call .*2 entities/)).toBeVisible();
  await panel.getByRole("button", { name: "Select model", exact: true }).click();
  await page.getByRole("option", { name: /model-b/ }).click();
  await expect(panel.getByText(/openai\/model-a/)).toHaveCount(0);
  await expect(mode).toHaveValue("");
  await expect(mode.locator('option[value="tools"]')).toHaveCount(0);
  await mode.selectOption("json_mode");
  await probe.click();
  await expect(panel.getByRole("alert")).toHaveText("Endpoint rejected JSON");
  await mode.selectOption("markdown_json_mode");
  await expect(panel.getByRole("alert")).toHaveCount(0);
  await panel.getByRole("button", { name: "Select model", exact: true }).click();
  await page.getByRole("option", { name: /model-a/ }).click();
  await expect(mode).toHaveValue("markdown_json_mode");
  expect(requests.map(d => [d.model_id, d.instructor_mode])).toEqual([["model-a", "tools"], ["model-b", "json_mode"]]);
  expect(changes).toEqual([]);
});

test("Cognee settings separate deadlines and preserve overrides across edits and tabs", async ({ page }, info) => {
  const fields: CogneeSettingField[] = [
    { key: "enabled", type: "bool", section: "models" },
    { key: "timeout_seconds", type: "float", section: "recall", min: 1 },
    { key: "search_types", type: "string_list", section: "recall", advanced: true },
    { key: "pipeline_timeout_seconds", type: "float", section: "sync", min: 1 },
    { key: "sync_batch_size", type: "int", section: "sync", min: 1 },
    { key: "sync_max_documents_per_group", type: "int", section: "sync", advanced: true, min: 1 },
    { key: "sync_max_characters_per_group", type: "int", section: "sync", advanced: true, min: 1 },
    { key: "native_watchdog_enabled", type: "bool", section: "storage", advanced: true },
    { key: "compact_cleanup_interval_seconds", type: "float", section: "storage", advanced: true, min: 60 },
    { key: "compact_cleanup_version_threshold", type: "int", section: "storage", advanced: true, min: 0 },
    { key: "compact_cleanup_growth_mb", type: "float", section: "storage", advanced: true, min: 0 },
    { key: "compact_max_versions_per_run", type: "int", section: "storage", min: 1 },
    { key: "compact_cleanup_budget_seconds", type: "float", section: "storage", advanced: true, min: 0 },
    { key: "data_root", type: "string", section: "storage", read_only: true, advanced: true },
  ];
  let config = {
    enabled: true, timeout_seconds: 300, pipeline_timeout_seconds: 3600, sync_batch_size: 2,
    sync_max_documents_per_group: 64, sync_max_characters_per_group: 192000,
    native_watchdog_enabled: true, data_root: "/data/memory/cognee", search_types: ["CHUNKS"],
    compact_cleanup_interval_seconds: 600,
    compact_cleanup_version_threshold: 1000, compact_cleanup_growth_mb: 256,
    compact_max_versions_per_run: 1000, compact_cleanup_budget_seconds: 120,
    chat: { source: "auto", model_id: "", provider: "openai", model: "", api_key: "", endpoint: "",
      api_version: "", instructor_mode: "", max_completion_tokens: 0, reasoning_effort: "",
      extra_args: { top_p: 0.9 } as Record<string, unknown> },
    embedding: { source: "auto", model_id: "", provider: "openai", model: "", api_key: "", endpoint: "", dimensions: 0 },
    options: { chat_providers: ["openai"], embed_providers: ["openai"], instructor_modes: ["", "tools", "json_mode"],
      reasoning_efforts: ["", "low", "high"], settings_fields: fields },
  };
  const patches: Record<string, unknown>[] = [];
  let rejectNextSave = false;
  await page.route("**/api/memory/cognee/config", async (route) => {
    if (route.request().method() === "PUT") {
      const patch = route.request().postDataJSON();
      patches.push(patch);
      if (rejectNextSave) {
        rejectNextSave = false;
        return route.fulfill({ status: 400, json: { detail: "Embedding compatibility check rejected this change" } });
      }
      config = { ...config, ...patch };
    }
    await route.fulfill({ json: config });
  });
  await page.route("**/api/memory/cognee/status", (route) => route.fulfill({ json: {
    availability: { installed: true, enabled: true, ready: true, version: "1.6.5" },
    projection: null, sync: { running: false, pending: 0, failed: 0, synced: 3, configuration_pending: true },
    resolved: { chat: { model: "test-model", request_timeout_seconds: 120 }, embedding: {} },
  } }));
  await page.goto("/webui/memory?tab=cognee");
  await page.getByRole("button", { name: "Models and configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Models and configuration" });
  const models = dialog.getByRole("tabpanel", { name: "Extraction models", exact: true });
  const timeout = models.getByRole("spinbutton", { name: "Model request timeout (seconds)" });
  await expect(dialog).toHaveCSS("opacity", "1");
  await page.screenshot({ path: info.outputPath("cognee-settings-overview.png") });
  await expect(timeout).toHaveValue("");
  await expect(models.getByText("Active request timeout: 120 seconds")).toBeVisible();
  await timeout.fill("0");
  await expect(models.getByRole("alert")).toContainText("greater than 0");
  await expect(models.getByRole("button", { name: "Save", exact: true }).first()).toBeDisabled();
  await timeout.fill("300");
  await models.getByRole("button", { name: "Custom", exact: true }).first().click();
  await models.getByRole("button", { name: "Auto", exact: true }).first().click();
  expect(patches).toHaveLength(0);
  await dialog.getByRole("tab", { name: "Recall queries" }).click();
  await expect(dialog.getByRole("spinbutton", { name: "Query call timeout (seconds)" })).toHaveValue("300");
  await dialog.getByRole("tab", { name: "Extraction models", exact: true }).click();
  await expect(timeout).toHaveValue("300");
  await models.getByRole("button", { name: "Save", exact: true }).first().click();
  await expect.poll(() => patches.length).toBe(1);
  expect(config.chat.extra_args).toEqual({ top_p: 0.9, timeout: 300 });
  expect(config.timeout_seconds).toBe(300);
  expect(config.pipeline_timeout_seconds).toBe(3600);
  await expect(models.getByRole("button", { name: "Saved", exact: true }).first()).toBeVisible();
  await page.screenshot({ path: info.outputPath("cognee-model-timeout.png") });
  await timeout.fill("");
  await models.getByRole("button", { name: "Save", exact: true }).first().click();
  await expect.poll(() => patches.length).toBe(2);
  expect(config.chat.extra_args).toEqual({ top_p: 0.9 });
  await dialog.getByRole("tab", { name: "Sync and build" }).click();
  await expect(dialog.getByRole("spinbutton", { name: "Build stage timeout (seconds)" })).toHaveValue("3600");
  await dialog.getByRole("spinbutton", { name: "Build stage timeout (seconds)" }).fill("4200");
  await dialog.getByRole("tabpanel", { name: "Sync and build" }).locator("summary").filter({ hasText: "Advanced settings" }).click();
  await expect(dialog.getByRole("spinbutton", { name: "Document changes per publication" })).toHaveValue("64");
  await dialog.getByRole("spinbutton", { name: "Document changes per publication" }).fill("32");
  await dialog.getByRole("spinbutton", { name: "New text characters per publication" }).fill("96000");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(3);
  expect(patches[2]).toEqual({ pipeline_timeout_seconds: 4200,
    sync_max_documents_per_group: 32, sync_max_characters_per_group: 96000 });
  await dialog.getByRole("tab", { name: "Storage protection" }).click();
  const storage = dialog.getByRole("tabpanel", { name: "Storage protection" });
  await storage.locator("summary").filter({ hasText: "Advanced settings" }).click();
  await expect(storage.getByRole("spinbutton", { name: "Version Cleanup Interval (s)" })).toHaveValue("600");
  await storage.getByRole("spinbutton", { name: "Version Cleanup Interval (s)" }).fill("120");
  await expect(storage.getByRole("spinbutton", { name: "Version growth cleanup threshold" })).toHaveValue("1000");
  await storage.getByRole("spinbutton", { name: "Version growth cleanup threshold" }).fill("500");
  await storage.getByRole("spinbutton", { name: "Vector-store growth cleanup threshold (MB)" }).fill("128");
  await expect(storage.getByRole("spinbutton", { name: "Versions to clean per round" })).toHaveValue("1000");
  await storage.getByRole("spinbutton", { name: "Versions to clean per round" }).fill("5000");
  await storage.getByRole("spinbutton", { name: "Cleanup continuation budget (seconds)" }).fill("300");
  await storage.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(4);
  expect(patches[3]).toEqual({ compact_cleanup_interval_seconds: 120,
    compact_cleanup_version_threshold: 500, compact_cleanup_growth_mb: 128,
    compact_max_versions_per_run: 5000, compact_cleanup_budget_seconds: 300 });
  await expect(storage.getByText("/data/memory/cognee", { exact: true })).toBeVisible();
  await expect(storage.getByRole("textbox")).toHaveCount(0);
  await expect(dialog.getByRole("link", { name: "View storage location in unified data management" })).toHaveAttribute("href", "/webui/data");
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("cognee-storage-settings.png") });

  await dialog.getByRole("tab", { name: "Extraction models", exact: true }).click();
  const unlock = models.getByRole("switch", { name: "Allow embedding model edits", exact: true });
  const unlockDialog = page.getByRole("dialog", { name: "Unlock embedding model settings?", exact: true });
  await expect(unlock).not.toBeChecked();
  await expect(models.getByRole("button", { name: "Pinned model", exact: true }).nth(1)).toBeDisabled();
  await unlock.click();
  await expect(unlockDialog).toContainText("full rebuild and verification");
  await unlockDialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(unlock).not.toBeChecked();
  expect(patches).toHaveLength(4);
  await unlock.click();
  await unlockDialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(unlock).toBeChecked();
  await models.getByRole("button", { name: "Pinned model", exact: true }).first().click();
  await models.getByRole("button", { name: "Pinned model", exact: true }).nth(1).click();
  const cards = models.locator("section").filter({ has: page.getByRole("button", { name: "Auto", exact: true }) });
  await expect(cards).toHaveCount(2);
  if (info.project.name === "desktop") {
    const boxes = await cards.evaluateAll(elements => elements.map(element => element.getBoundingClientRect().toJSON()));
    expect(Math.abs(boxes[0].height - boxes[1].height)).toBeLessThan(2);
    expect(boxes[0].y).toBe(boxes[1].y);
    const picker = await cards.first().getByRole("button", { name: "Select model", exact: true }).last().boundingBox();
    const reasoning = await models.getByRole("combobox", { name: "Reasoning effort", exact: true }).boundingBox();
    expect(picker).not.toBeNull();
    expect(reasoning).not.toBeNull();
    expect(Math.abs(picker!.y - reasoning!.y)).toBeLessThan(2);
  }
  expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await models.getByRole("button", { name: "Help: Model request timeout (seconds)", exact: true }).click();
  const help = page.getByRole("dialog", { name: "Model request timeout (seconds)", exact: true });
  await expect(help).toContainText("Leave blank to inherit");
  await page.keyboard.press("Escape");
  await expect(help).toBeHidden();
  await expect(dialog).toHaveAttribute("data-state", "open");
  await page.screenshot({ path: info.outputPath("cognee-model-layout.png"), animations: "disabled" });
  await unlock.click();
  await expect(unlock).not.toBeChecked();
  expect(patches).toHaveLength(4);
  expect(config.embedding.source).toBe("auto");

  const toggle = models.getByRole("switch", { name: "Enable Cognee", exact: true });
  await expect(toggle).toBeChecked();
  await toggle.click();
  const disable = page.getByRole("dialog", { name: "Disable “Enable Cognee”?", exact: true });
  await expect(disable).toContainText("Click Save to apply");
  await disable.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(toggle).toBeChecked();
  expect(patches).toHaveLength(4);
  await toggle.click();
  await disable.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(toggle).not.toBeChecked();
  expect(patches).toHaveLength(4);
  await models.locator("section").filter({ has: page.getByRole("switch", { name: "Enable Cognee", exact: true }) }).getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(5);
  expect(patches[4]).toEqual({ enabled: false });
  await toggle.click();
  const enable = page.getByRole("dialog", { name: "Enable “Enable Cognee”?", exact: true });
  await enable.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(toggle).toBeChecked();
  expect(patches).toHaveLength(5);
  await models.locator("section").filter({ has: page.getByRole("switch", { name: "Enable Cognee", exact: true }) }).getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(6);
  expect(patches[5]).toEqual({ enabled: true });
  await toggle.click();
  await disable.getByRole("button", { name: "Confirm", exact: true }).click();
  await unlock.click();
  await unlockDialog.getByRole("button", { name: "Confirm", exact: true }).click();
  const embedding = cards.nth(1);
  await embedding.getByRole("button", { name: "Custom", exact: true }).click();
  await embedding.getByRole("textbox", { name: "Model identifier", exact: true }).fill("openai/new-embedding");
  await expect(embedding.getByRole("button", { name: "Save", exact: true })).toHaveCount(1);
  rejectNextSave = true;
  await embedding.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(7);
  await expect(embedding.getByRole("alert")).toContainText("Embedding compatibility check rejected");
  await expect(unlock).toBeChecked();
  await expect(toggle).not.toBeChecked();
  expect(config.enabled).toBe(true);
  expect(config.embedding.model).toBe("");
  await expect(embedding.getByRole("textbox", { name: "Model identifier", exact: true })).toHaveValue("openai/new-embedding");
  await embedding.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => patches.length).toBe(8);
  expect(patches[7]).toEqual({ enabled: false, embedding: config.embedding });
  expect(config.embedding.model).toBe("openai/new-embedding");
  await expect(unlock).not.toBeChecked();
  await expect(embedding.getByRole("textbox", { name: "Model identifier", exact: true })).toBeDisabled();
  await unlock.click();
  await unlockDialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Models and configuration", exact: true }).click();
  await expect(unlock).not.toBeChecked();
  if (info.project.name === "desktop") {
    await dialog.getByRole("button", { name: "Close", exact: true }).click();
    await page.getByRole("button", { name: "Appearance & language", exact: true }).click();
    await page.getByRole("button", { name: "Switch to dark theme", exact: true }).click();
    await page.getByRole("button", { name: "简体中文", exact: true }).click();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "模型与配置", exact: true }).click();
    const chineseDialog = page.getByRole("dialog", { name: "模型与配置", exact: true });
    await chineseDialog.getByRole("button", { name: "指定模型", exact: true }).first().click();
    await expect(chineseDialog.getByRole("button", { name: "指定模型", exact: true }).nth(1)).toBeDisabled();
    await expect(chineseDialog).toHaveCSS("opacity", "1");
    await page.screenshot({ path: info.outputPath("cognee-model-layout-zh.png"), animations: "disabled" });
  }
});
