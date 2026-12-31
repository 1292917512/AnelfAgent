import AxeBuilder from "@axe-core/playwright";
import { test, expect, activityCategory, openActivityDetails, openWebChat, closeWebChatOverlay, installEventStream } from "./fixtures";
import type { ActivityRun } from "../src/lib/types/activity";

function activity(id: string, patch: Partial<ActivityRun> = {}): ActivityRun {
  return {
    id, revision: 1, scope: "group_qq:42", origin_scope: "group_qq:42", source: { scope: "group_qq:42", kind: "group", channel: "qq", target: "42", session: "" },
    actor: "", label: "Inspect deployment and report the service status", kind: "conversation", input: "[channel:qq][group_id:42][name:Operator] Inspect deployment and report the service status", owner_id: "", parent_id: "", status: "running", started_at: Date.now() / 1000 - 24, updated_at: Date.now() / 1000, ended_at: null, entry_count: 5, truncated: false,
    entries: [
      { id: "llm", kind: "model", name: "review-model", status: "done", duration_ms: 2300, ts: Date.now() / 1000 - 24 },
      { id: "thought", kind: "thinking", content: "Check [channel:qq] and [group_id:42] before reporting the deployment result.", ts: Date.now() / 1000 - 24 },
      { id: "tool", kind: "tool", name: "inspect_service", arguments: '{"target":"group_qq:42","path":"note.txt"}', targets: [{ key: "target", value: "group_qq:42" }, { key: "path", value: "note.txt" }], request_id: "request-review-1", status: "done", result: "Service is healthy. No restart needed.", duration_ms: 1280, ts: Date.now() / 1000 - 20 },
      { id: "plan", kind: "plan", goal: "Check the deployment", status: "running", ts: Date.now() / 1000 - 18, steps: [{ content: "Inspect service status", status: "completed", note: "Healthy" }, { content: "Validate settings", status: "in_progress", note: "" }] },
      { id: "delegation", kind: "delegation", goal: "Validate deployment settings", agent: "Reviewer", status: "running", background: true, run_id: "child", ts: Date.now() / 1000 - 12 },
    ], ...patch,
  };
}

test("round limits link from the workspace to the editable advanced configuration", async ({ page }, info) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const run = activity("round-limit", { status: "budget_exhausted", ended_at: Date.now() / 1000, entries: [], entry_count: 0,
    limit: { kind: "iterations", value: 8, config_keys: ["max_tool_iterations"] } });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "limited", revision: 1, runs: [run] } }));
  let value = 8;
  const field = () => ({ key: "max_tool_iterations", description: "Maximum tool rounds", type: "integer", value, default: 0,
    editable: true, advanced: true, min: 0, max: null, step: null, unit: "", tag: "", options: null,
    source: "mind", value_source: "configured", environment_variable: null });
  await page.route("**/api/config/meta", (route) => route.fulfill({ json: { groups: [{ group: "mind/core", items: [field()] }] } }));
  await page.route("**/api/config/meta/max_tool_iterations", async (route) => {
    value = Number(route.request().postDataJSON().value);
    await route.fulfill({ json: { status: "ok", key: "max_tool_iterations", value } });
  });
  await page.goto("/webui/");
  await expect(page.getByRole("alert").filter({ hasText: "8-round limit" })).toBeVisible();
  await page.screenshot({ path: info.outputPath("iteration-limit.png") });
  await page.getByRole("link", { name: /Open settings.*max_tool_iterations/ }).click();
  await expect(page).toHaveURL(/\/webui\/config\?key=max_tool_iterations$/);
  const input = page.getByRole("spinbutton", { name: "Maximum tool rounds" });
  await expect(input).toBeVisible();
  await expect(page.locator('[data-config-highlight="true"]')).toBeFocused();
  await page.screenshot({ path: info.outputPath("iteration-config.png") });
  await input.fill("0");
  await input.press("Tab");
  await expect.poll(() => value).toBe(0);
  await page.reload();
  await expect(input).toHaveValue("0");
  expect(errors).toEqual([]);
});

test("execution controls follow runtime capability and only Web conversations can continue", async ({ page }, info) => {
  const scope = "user_webui:web_user#control";
  const run = activity("web-control", { scope, origin_scope: scope, entries: [], entry_count: 0, can_stop: true,
    source: { scope, kind: "user", channel: "webui", target: "web_user", session: "control" } });
  let stopCalls = 0;
  let resumeCalls = 0;
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "control", revision: run.revision, runs: [run] } }));
  await page.route("**/api/workspace/activity/web-control/stop", async (route) => {
    stopCalls++;
    Object.assign(run, { status: "cancelled", ended_at: Date.now() / 1000, revision: 2, control: "stopping" });
    await route.fulfill({ json: { status: "ok", interrupted: true } });
  });
  await page.route("**/api/workspace/activity/web-control/resume", async (route) => {
    resumeCalls++;
    Object.assign(run, { control: "resumed", revision: 3 });
    await route.fulfill({ json: { status: "accepted" } });
  });
  await page.goto("/webui/");
  const stop = page.getByRole("button", { name: "Stop execution", exact: true });
  await expect(stop).toBeVisible();
  await stop.click();
  const resume = page.getByRole("button", { name: "Continue execution", exact: true });
  await expect(resume).toBeVisible();
  const heading = await page.locator(".activity-heading-title").boundingBox();
  const controls = await page.locator(".activity-heading-controls").boundingBox();
  expect(heading && controls && heading.x + heading.width <= controls.x).toBeTruthy();
  await page.screenshot({ path: info.outputPath("stopped-web-execution.png") });
  await resume.click();
  await expect(page.getByRole("button", { name: "Continuation requested", exact: true })).toBeDisabled();
  expect(stopCalls).toBe(1);
  expect(resumeCalls).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  Object.assign(run, { source: { ...run.source, channel: "qq", target: "123" } });
  await page.reload();
  await expect(page.getByRole("button", { name: /Stop execution|Continue execution|Continuation requested/ })).toHaveCount(0);
});

test("live notifications and tool inspections support hover, touch and keyboard", async ({ page, isMobile }, info) => {
  const run = activity("notifications");
  run.entries = run.entries.slice(0, 3);
  run.entries.push({ id: "new-context", kind: "notice", origin: "cross_channel", iteration: 2, count: 2, deferred: 1, ts: Date.now() / 1000,
    items: [
      { source: { scope: "user_qq:9", kind: "user", channel: "qq", target: "9", session: "" }, role: "user", message_id: "message-9", ts: Date.now() / 1000,
        content: "[channel:qq][uid:9][message_id:message-9] Please pause deployment and check the new requirement." },
      { source: { scope: "user_webui:web_user#review", kind: "user", channel: "webui", target: "web_user", session: "review" }, role: "assistant", message_id: "message-10", ts: Date.now() / 1000,
        content: "[channel:webui][session_id:review] Deployment is paused. Inspecting service settings." },
    ] });
  run.entries.push({ id: "recovery", kind: "notice", origin: "recovery", iteration: 3, count: 1, deferred: 0, ts: Date.now() / 1000,
    items: [{ source: run.source, role: "system", message_id: "", ts: 0,
      content: "Jev allows recovery: inspect the verified working directory before retrying (decision-model, 250ms)." }] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 2, runs: [run] } }));
  await page.goto("/webui/");
  const recovery = page.getByRole("button", { name: "View details: Tool recovery decision", exact: true });
  await expect(recovery).toHaveCount(1);
  await recovery.click();
  const recoveryDialog = page.getByRole("dialog", { name: "Tool recovery decision", exact: true });
  await expect(recoveryDialog).toContainText("decision-model, 250ms");
  await expect(recoveryDialog).toContainText("tool permissions");
  expect(await recoveryDialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await recoveryDialog.getByRole("button", { name: "Close", exact: true }).click();
  const notice = page.getByRole("button", { name: "View details: Cross-conversation awareness", exact: true });
  await expect(notice).toContainText("Round 2 context");
  await notice.click();
  const dialog = page.getByRole("dialog", { name: "Cross-conversation awareness", exact: true });
  await expect(dialog).toContainText("Inclusion does not mean they have been handled or answered");
  await expect(dialog).toContainText("Received message");
  await expect(dialog).toContainText("Sent message");
  await expect(dialog).toContainText("At least 1 more messages");
  await expect(dialog.locator('[title="message_id: message-9"]')).toBeVisible();
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("notification-inspection.png"), animations: "disabled" });
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await expect(notice).toBeFocused();
  const tool = page.getByRole("button", { name: "View details: inspect_service", exact: true });
  if (!isMobile) {
    await tool.hover();
    await expect(page.getByRole("dialog", { name: "Preview: inspect_service", exact: true })).toContainText("Service is healthy");
  }
  await tool.click();
  const toolDialog = page.getByRole("dialog", { name: "inspect_service", exact: true });
  await expect(toolDialog.getByRole("region", { name: "Result", exact: true })).toContainText("Service is healthy");
  await expect(toolDialog).toContainText("request-review-1");
  await expect(toolDialog).toHaveCSS("animation-name", "surface-enter");
  await expect(page.getByRole("dialog", { name: "Preview: inspect_service", exact: true })).toHaveCount(0);
  await expect(toolDialog).toHaveCSS("opacity", "1");
  const accessibility = await new AxeBuilder({ page }).include('[role="dialog"]').analyze();
  expect(accessibility.violations).toEqual([]);
  const closingState = await toolDialog.getByRole("button", { name: "Close", exact: true }).evaluate((button) => {
    (button as HTMLButtonElement).click();
    return new Promise<string | undefined>((resolve) => queueMicrotask(() => resolve(button.closest('[role="dialog"]')?.getAttribute("data-state") ?? undefined)));
  });
  expect(closingState).toBe("closed");
  await expect(toolDialog).toHaveCount(0);
  await expect(tool).toBeFocused();
  await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; document.documentElement.classList.add("dark"); });
  await page.screenshot({ path: info.outputPath("notifications-dark.png"), animations: "disabled" });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await tool.click();
  await expect(toolDialog).toHaveCSS("animation-name", "none");
  await page.keyboard.press("Escape");
  await expect(toolDialog).toHaveCount(0);
});

test("memory tool references open the resolved project file instead of a workspace namesake", async ({ page }) => {
  const run = activity("notes", { entries: [
    { id: "read-note", kind: "tool", name: "read_memory_file", status: "done", ts: Date.now() / 1000, duration_ms: 24,
      arguments: '{"file_path":"memory/note.md"}', targets: [{ key: "file_path", value: "memory/note.md", path: "config/memory/note.md", root: "project" }], request_id: "read-note", result: "Memory content" },
    { id: "external-note", kind: "tool", name: "read_memory_file", status: "done", ts: Date.now() / 1000,
      arguments: '{"file_path":"memory/external.md"}', targets: [{ key: "file_path", value: "memory/external.md", path: "/data/external.md", root: "external" }], request_id: "external-note", result: "Memory content" },
  ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 1, runs: [run] } }));
  const reads: string[] = [];
  page.on("request", (request) => { if (new URL(request.url()).pathname === "/api/workspace/file") reads.push(request.url()); });
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await expect(execution.getByRole("button", { name: /memory\/external.md/ })).toHaveCount(0);
  await execution.locator(".activity-tool").filter({ hasText: "memory/note.md" }).getByRole("button", { name: "View details: read_memory_file", exact: true }).click();
  const details = page.getByRole("dialog", { name: "read_memory_file", exact: true });
  await details.getByRole("button", { name: "memory/note.md Memory", exact: true }).click();
  await expect(details).toHaveCount(0);
  await expect(page.getByText("project content", { exact: true })).toBeVisible();
  expect(new Set(reads).size).toBe(1);
  const read = reads[0];
  if (!read) throw new Error("The project file was not requested");
  expect(new URL(read).searchParams.get("root")).toBe("project");
  expect(new URL(read).searchParams.get("path")).toBe("config/memory/note.md");
});

test("clearing finished process protects active work then clears the last round without changing Web history", async ({ page }, info) => {
  await installEventStream(page);
  const previous = activity("previous", { status: "completed", started_at: 1, ended_at: 2, updated_at: 2, entries: [] });
  const current = activity("current");
  let snapshot = { epoch: "test", revision: 2, runs: [previous, current] };
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: snapshot }));
  await page.route("**/api/workspace/activity/history", (route) => {
    expect(route.request().method()).toBe("DELETE");
    snapshot = { ...snapshot, revision: snapshot.revision + 1, runs: snapshot.runs.filter((run) => run.status === "running") };
    return route.fulfill({ json: snapshot });
  });
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: [{ id: 1, role: "assistant", content: "Web conversation stays here", ts: 1 }] }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  const clear = execution.getByRole("button", { name: "Clear finished", exact: true });
  await expect(clear).toBeEnabled();
  await clear.click();
  await expect(clear).toBeDisabled();
  await expect(execution.locator(".activity-history-link")).toHaveCount(0);
  await expect(execution.getByText("inspect_service", { exact: true })).toBeVisible();
  const finished = { ...current, revision: 4, status: "completed", ended_at: Date.now() / 1000,
    entries: current.entries.map((entry) => "status" in entry ? { ...entry, status: "done" as const } : entry) };
  snapshot = { ...snapshot, revision: 4, runs: [finished] };
  await page.evaluate((data) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity_end", data } })), { epoch: "test", run: finished });
  await expect(clear).toBeEnabled();
  await expect(execution.locator(".activity-run-outcome")).toContainText("This execution is complete");
  await page.screenshot({ path: info.outputPath("finished-execution.png"), animations: "disabled" });
  await clear.click();
  await expect(execution.getByText("No execution records yet", { exact: true })).toBeVisible();
  await expect(clear).toBeDisabled();
  await page.evaluate((data) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity", data } })), { epoch: "test", run: finished });
  await expect(execution.locator("[data-activity-run]")).toHaveCount(0);
  await openWebChat(page);
  await expect(page.getByText("Web conversation stays here", { exact: true })).toBeVisible();
  await page.reload();
  await expect(execution.getByRole("button", { name: "Clear finished", exact: true })).toBeDisabled();
  await expect(execution.getByText("No execution records yet", { exact: true })).toBeVisible();
});

test("reasoning completion and execution outcome remain distinct across live updates", async ({ page }, info) => {
  await installEventStream(page);
  const started = Date.now() / 1000 - 5;
  const model = { id: "model", kind: "model" as const, generation: 1, name: "Reasoning model", status: "running", ts: started };
  let run = activity("outcome", { started_at: started, entries: [model,
    { id: "thought", kind: "thinking", generation: 1, ts: started + 1, content: "Check the execution evidence before reporting the result." },
  ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "outcome", revision: run.revision, runs: [run] } }));
  const publish = async (patch: Partial<ActivityRun>) => {
    run = { ...run, ...patch, revision: run.revision + 1 };
    await page.evaluate((data) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity", data } })), { epoch: "outcome", run });
  };
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  const clear = execution.getByRole("button", { name: "Clear finished", exact: true });
  await expect(clear).toBeDisabled();
  await expect(execution.locator(".activity-model-state")).toHaveText("Thinking");
  await page.screenshot({ path: info.outputPath("reasoning-active.png"), animations: "disabled" });
  await publish({ entries: [{ ...model, status: "done", duration_ms: 2300 }, run.entries[1]!] });
  await expect(execution.locator(".activity-model-state")).toHaveText("Thought complete");
  await expect(execution.locator(".activity-round-summary .activity-run-status")).toHaveText("Running");
  await expect(execution.locator(".activity-run-outcome")).toHaveCount(0);
  await expect(execution.getByText("Check the execution evidence before reporting the result.", { exact: true })).toHaveCount(0);
  await execution.getByRole("button", { name: /^Reasoning model/ }).click();
  await expect(execution.getByText("Check the execution evidence before reporting the result.", { exact: true })).toBeVisible();
  await publish({ status: "completed", ended_at: started + 4, entries: [...run.entries,
    { id: "background", kind: "delegation", ts: started + 2, agent: "Reviewer", goal: "Review the result", status: "queued", background: true },
  ] });
  await expect(execution.locator(".activity-round-summary .activity-run-status")).toHaveText("Background work pending");
  await expect(execution.locator(".activity-run-outcome")).toContainText("background work is running or queued");
  await expect(clear).toBeDisabled();
  await publish({ entries: run.entries.map((entry) => entry.kind === "delegation" ? { ...entry, status: "done" } : entry) });
  await expect(clear).toBeEnabled();
  await expect(execution.locator(".activity-round-summary .activity-run-status")).toHaveText("Completed");
  await expect(execution.locator(".activity-run-outcome")).toContainText("This execution is complete");
  expect(await execution.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("reasoning-finished-light.png"), animations: "disabled" });
  await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; document.documentElement.classList.add("dark"); });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(execution.locator(".activity-run-outcome")).toHaveCSS("animation-name", "none");
  await page.screenshot({ path: info.outputPath("reasoning-finished-dark.png"), animations: "disabled" });
  await publish({ status: "interrupted" });
  await expect(execution.locator(".activity-round-summary .activity-run-status")).toHaveText("Interrupted");
  await expect(execution.locator(".activity-run-outcome")).not.toContainText("This execution is complete");
  await publish({ status: "failed", error: "Execution did not complete" });
  await expect(execution.locator(".activity-run-outcome")).toContainText("Execution did not complete");
  await expect(execution.locator(".activity-run-outcome .activity-run-status")).toHaveAttribute("data-tone", "error");
});

test("failed delivery stays inspectable without treating a deferred wait or timeout as another failure", async ({ page }, info) => {
  const ts = Date.now() / 1000 - 15;
  const tool = { kind: "tool" as const, arguments: "{}", targets: [], request_id: "request", ts };
  const run = activity("delivery", { entries: [
    { ...tool, id: "send", name: "send_message", status: "error", duration_ms: 7,
      result: JSON.stringify({ error: "Delivery was rejected", hint: "Use Markdown to mention a group member" }) },
    { ...tool, id: "deferred", name: "wait_background_tasks", status: "error", outcome: "deferred", ts: ts + 1 },
    { ...tool, id: "accepted", name: "launch", status: "done", outcome: "accepted", ts: ts + 2 },
    { ...tool, id: "wait", name: "wait_background_tasks", status: "done", outcome: "incomplete", ts: ts + 3,
      result: JSON.stringify({ ok: true, done: false, reason: "timeout" }) },
    { ...tool, id: "verify", name: "send_message", status: "error", outcome: "unknown", ts: ts + 4,
      result: JSON.stringify({ error: "Delivery could not be verified" }) },
  ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 2, runs: [run] } }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  const issues = execution.getByRole("button", { name: "View details: Tool issues this round" });
  await expect(issues).toHaveText("2");
  await expect(execution.locator(".activity-tool-trigger")).toHaveText([
    /send_messageFailed/, /^wait_background_tasksDeferred$/, /Accepted/, /Wait timed out/, /Unconfirmed/,
  ]);
  await expect(execution.locator(".activity-tool .text-ok")).toHaveCount(0);
  await expect(execution.locator(".activity-heading")).toBeInViewport();
  await page.screenshot({ path: info.outputPath("delivery-outcomes.png"), animations: "disabled" });
  await issues.click();
  const dialog = page.getByRole("dialog", { name: "Tool issues this round" });
  await expect(dialog.getByText("Delivery was rejected")).toBeVisible();
  await expect(dialog.getByText("Delivery could not be verified")).toBeVisible();
  await dialog.locator("summary").last().click();
  await expect(dialog.getByText("Use Markdown to mention a group member")).toBeVisible();
});

test("context evidence, tagged results and cache facts remain readable on narrow screens", async ({ page }) => {
  const run = activity("evidence", { entries: [
    { id: "context", kind: "context", status: "done", duration_ms: 2300, ts: Date.now() / 1000, block_count: 1,
      blocks: [{ layer: "memory", label: "Matched memory and skill candidates", content: "[group_id:42][topic:review] Evidence BLUE-42; candidate skill review-check." }] },
    { id: "model", kind: "model", name: "review-model", status: "done", duration_ms: 8100, ts: Date.now() / 1000,
      usage: { total_input_tokens: 12000, completion_tokens: 300, cache_observable: false, cache_read_input_tokens: 0 } },
    { id: "receipt", kind: "tool", name: "read_file", arguments: '{"file_path":"review/task-a.txt"}', targets: [], request_id: "request-42", status: "error", duration_ms: 12, ts: Date.now() / 1000,
      result: JSON.stringify({ error: "Missing file for [group_id:42]", hint: "Verify the path before retrying.", diagnostic: { request_id: "request-42" } }) },
  ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 2, runs: [run] } }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await expect(execution.getByText("Cache not reported", { exact: true })).toBeVisible();
  await expect(execution.getByText("Cached 0%", { exact: true })).toHaveCount(0);
  await expect(execution.getByRole("button", { name: "Memory and context 2s", exact: true })).toHaveAttribute("aria-expanded", "false");
  await execution.getByRole("button", { name: "Memory and context 2s", exact: true }).click();
  await execution.locator(".activity-context-detail summary").click();
  await expect(execution.getByText("Evidence BLUE-42", { exact: false })).toBeVisible();
  await expect(execution.locator('[title="topic: review"]')).toBeVisible();
  await execution.getByRole("button", { name: "View details: read_file", exact: true }).click();
  const details = page.getByRole("dialog", { name: "read_file", exact: true });
  await expect(details.getByText("Verify the path before retrying.", { exact: true })).toBeVisible();
  await details.getByText("Arguments and full receipt", { exact: true }).click();
  await expect(details.getByRole("region", { name: "Full receipt", exact: true })).toContainText("request-42");
  await details.getByRole("button", { name: "Close", exact: true }).click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include(".activity-pane").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("workspace shows the global live process beside actual Web messages", async ({ page, isMobile }, info) => {
  const parent = activity("global");
  const child = activity("child", { parent_id: "global", kind: "delegation", owner_id: "delegation", actor: "Reviewer", label: "Validate deployment settings", input: "Validate deployment settings", entries: [
    { id: "child-thought", kind: "thinking", content: "Reviewing settings while the main conversation continues.", ts: Date.now() / 1000 - 10 },
    { id: "child-tool", kind: "tool", name: "read_deployment_settings", status: "running", ts: Date.now() / 1000 - 8, arguments: '{"path":"note.txt"}', targets: [{ key: "path", value: "note.txt" }], request_id: "child-request" },
  ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 2, runs: [parent, child] } }));
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: [{ id: 1, role: "assistant", content: "Your Web message was received.", ts: Date.now() / 1000,
    thinking: "Internal Web reasoning stays outside this pane", toolCalls: [{ call_id: "old", name: "old_web_tool", status: "done" }] }] }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await expect(execution).toBeVisible();
  await expect(execution.getByRole("tab")).toHaveCount(0);
  await expect(execution.getByRole("button", { name: "Start Tracking", exact: true })).toHaveCount(0);
  const childCard = execution.locator('[data-activity-run="child"]');
  await expect(childCard.locator(".activity-run-heading")).toHaveAttribute("aria-expanded", "false");
  await expect(execution.getByText("read_deployment_settings", { exact: true })).toHaveCount(0);
  await childCard.locator(".activity-run-heading").click();
  await expect(execution.getByText("read_deployment_settings", { exact: true })).toBeVisible();
  await childCard.locator(".activity-run-heading").click();
  await expect(childCard.locator(".activity-thought-content")).toHaveCount(0);
  await expect(execution.getByText("Group 42", { exact: true }).first()).toBeVisible();
  await execution.locator(".activity-round-focus").click();
  const inspector = page.getByRole("dialog", { name: "View execution details", exact: true });
  await expect(inspector.getByText("inspect_service", { exact: true })).toBeVisible();
  await inspector.getByRole("button", { name: "Close", exact: true }).click();
  const parentCard = execution.locator('[data-activity-run="global"]');
  const model = parentCard.getByRole("button", { name: /^review-model/, exact: false });
  await expect(model).toHaveAttribute("aria-expanded", "false");
  await expect(parentCard.getByText("before reporting the deployment result.", { exact: false })).toHaveCount(0);
  await model.click();
  await expect(model).toHaveAttribute("aria-expanded", "true");
  await expect(parentCard.getByText("before reporting the deployment result.", { exact: false })).toBeVisible();
  await parentCard.getByRole("button", { name: "View details: inspect_service", exact: true }).click();
  const toolDetails = page.getByRole("dialog", { name: "inspect_service", exact: true });
  await expect(toolDetails.getByRole("region", { name: "Result", exact: true })).toContainText("Service is healthy");
  await expect(toolDetails.getByText("Call ID: tool", { exact: false })).toBeVisible();
  await toolDetails.getByRole("button", { name: "Close", exact: true }).click();
  await expect(parentCard.getByText("Validate settings", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("workspace-live-activity.png") });
  await parentCard.getByRole("button", { name: "View details: Reviewer", exact: true }).click();
  const delegateDetails = page.getByRole("dialog", { name: "Reviewer", exact: true });
  await delegateDetails.getByRole("button", { name: "View execution", exact: true }).click();
  await expect(inspector.getByText("read_deployment_settings", { exact: true })).toBeVisible();
  await expect(inspector.getByText("Reviewing settings while the main conversation continues.", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(inspector).toHaveCount(0);
  await expect(delegateDetails).toBeVisible();
  await expect(delegateDetails.getByRole("button", { name: "View execution", exact: true })).toBeFocused();
  await delegateDetails.getByRole("button", { name: "Close", exact: true }).click();
  await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; document.documentElement.classList.add("dark"); });
  await page.screenshot({ path: info.outputPath("workspace-live-activity-dark.png"), animations: "disabled" });
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  await expect(chat.getByText("Your Web message was received.", { exact: true })).toBeVisible();
  await expect(chat.getByText("old_web_tool", { exact: true })).toHaveCount(0);
  await expect(chat.getByText("Internal Web reasoning stays outside this pane", { exact: true })).toHaveCount(0);
  await expect(chat.getByText("read_deployment_settings", { exact: true })).toHaveCount(0);
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Keep this Web draft");
  await closeWebChatOverlay(page);
  await page.screenshot({ path: info.outputPath("workspace-paired-panes.png") });
  const results = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(results.violations.map((item) => ({ id: item.id, targets: item.nodes.map((node) => node.target) }))).toEqual([]);
  await openWebChat(page);
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep this Web draft");
  if (isMobile) await expect(page.getByRole("dialog", { name: "Web chat", exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("global activity snapshot failures are retryable without hiding Web messages", async ({ page }) => {
  let failed = true;
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => failed
    ? route.fulfill({ status: 503, json: { detail: "Activity temporarily unavailable" } })
    : route.fulfill({ json: { epoch: "test", revision: 1, runs: [activity("recovered")] } }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await expect(execution.getByRole("alert")).toContainText("Activity temporarily unavailable");
  failed = false;
  await execution.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(execution.getByText("inspect_service", { exact: true })).toBeVisible();
});

test("long execution keeps its heading fixed while tools are opened", async ({ page }) => {
  const run = activity("long", { entries: Array.from({ length: 24 }, (_, index) => ({
    id: `tool-${index}`, kind: "tool", name: `read_file_${index}`, status: "done", ts: Date.now() / 1000,
    arguments: '{"path":"note.txt"}', targets: [{ key: "path", value: "note.txt" }],
    result: "File content", duration_ms: 10, request_id: `request-${index}`,
  })) });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "test", revision: 1, runs: [run] } }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await execution.getByRole("button", { name: "View details: read_file_23", exact: true }).click();
  const details = page.getByRole("dialog", { name: "read_file_23", exact: true });
  await expect(details).toContainText("File content");
  await details.getByRole("button", { name: "Close", exact: true }).click();
  const geometry = await execution.evaluate((element) => ({
    height: element.clientHeight, content: element.scrollHeight,
    top: element.getBoundingClientRect().top,
    heading: element.querySelector("h2")?.getBoundingClientRect().top ?? -1,
    parentScroll: element.parentElement?.scrollTop ?? -1,
  }));
  expect(geometry.content).toBeLessThanOrEqual(geometry.height + 1);
  expect(geometry.heading).toBeGreaterThanOrEqual(geometry.top);
  expect(geometry.parentScroll).toBe(0);
});

test("only the current round mounts until the user scrolls into transient history", async ({ page, isMobile }) => {
  const old = activity("old", { label: "Earlier completed request", status: "completed", started_at: 10, ended_at: 20, updated_at: 20, entries: [] });
  const current = activity("current", { label: "Current live request", started_at: 30, entries: [] });
  let restarted = false;
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: {
    epoch: restarted ? "restarted" : "test", revision: 2, runs: restarted ? [] : [old, current],
  } }));
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  await expect(execution.locator('[data-activity-run="current"]')).toBeVisible();
  await expect(execution.locator('[data-activity-run="old"]')).toHaveCount(0);
  const feed = execution.locator(".activity-feed");
  if (isMobile) {
    await feed.dispatchEvent("touchstart", { touches: [{ identifier: 1, clientX: 100, clientY: 180 }] });
    await feed.dispatchEvent("touchend", { changedTouches: [{ identifier: 1, clientX: 100, clientY: 300 }] });
  } else await feed.dispatchEvent("wheel", { deltaY: -120 });
  await expect(execution.locator('[data-activity-run="old"]')).toBeVisible();
  await expect(execution.locator('[data-activity-run="current"]')).toHaveCount(0);
  await execution.getByRole("button", { name: "Follow paused", exact: true }).click();
  await expect(execution.locator('[data-activity-run="current"]')).toBeVisible();
  await expect(execution.locator('[data-activity-run="old"]')).toHaveCount(0);
  restarted = true;
  await page.reload();
  await expect(execution.locator("[data-activity-run]")).toHaveCount(0);
});

test("live bursts follow the tail, preserve reading position and expose reflection control", async ({ page }, info) => {
  await installEventStream(page);
  const now = Date.now() / 1000;
  const run = activity("follow", { scope: "reflect:follow", origin_scope: "", kind: "reflection", can_stop: true,
    source: { scope: "reflect:follow", channel: "", kind: "", target: "", session: "" }, started_at: now, entries: [
      { id: "model", kind: "model", generation: 1, name: "Test model", ts: now, status: "running" },
      { id: "reasoning", kind: "thinking", generation: 1, ts: now + 1, content: Array.from({ length: 60 }, (_, i) => `Step ${i}: checking execution evidence.\n\n`).join("") },
    ] });
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "follow", revision: run.revision, runs: [run] } }));
  await page.route("**/api/workspace/activity/follow/stop", (route) => {
    Object.assign(run, { status: "cancelled", can_stop: false, revision: run.revision + 1, ended_at: Date.now() / 1000 });
    return route.fulfill({ json: { status: "ok", interrupted: true } });
  });
  await page.goto("/webui/");
  const execution = page.getByRole("region", { name: "Global execution", exact: true });
  const feed = execution.locator(".activity-feed");
  const gap = () => feed.evaluate((element) => element.scrollHeight - element.clientHeight - element.scrollTop);
  await expect(execution.getByRole("button", { name: "Stop execution", exact: true })).toBeVisible();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await feed.dispatchEvent("wheel", { deltaY: 100 });
  await expect(feed).toHaveAttribute("data-following", "true");
  const append = async (label: string) => {
    const thought = run.entries[1];
    if (thought?.kind === "thinking") thought.content += `\n\n${label}`;
    run.revision++;
    await page.evaluate((record) => window.dispatchEvent(new CustomEvent("test-activity", {
      detail: { event: "activity", data: { epoch: "follow", run: record } },
    })), run);
  };
  await append("First streamed update");
  await expect(execution.getByText("First streamed update", { exact: true })).toBeVisible();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await feed.dispatchEvent("wheel", { deltaY: -150 });
  await feed.evaluate((element) => { element.scrollTop -= 150; });
  await expect(feed).toHaveAttribute("data-following", "false");
  const reading = await feed.evaluate((element) => element.scrollTop);
  await feed.evaluate((element) => { element.dataset.mountProbe = "retained"; });
  const viewport = page.viewportSize()!;
  await page.setViewportSize({ ...viewport, width: viewport.width < 960 ? 1200 : 1000 });
  await expect(feed).toHaveAttribute("data-following", "false");
  await page.setViewportSize(viewport);
  await expect(feed).toHaveAttribute("data-mount-probe", "retained");
  await expect(feed).toHaveAttribute("data-following", "false");
  await expect.poll(async () => Math.abs(await feed.evaluate((element) => element.scrollTop) - reading)).toBeLessThanOrEqual(2);
  for (let index = 0; index < 10; index++) await append(`Burst update ${index}`);
  await expect(execution.getByText("Burst update 9", { exact: true })).toBeAttached();
  expect(Math.abs(await feed.evaluate((element) => element.scrollTop) - reading)).toBeLessThanOrEqual(2);
  await feed.dispatchEvent("wheel", { deltaY: 200 });
  await feed.evaluate((element) => { element.scrollTop = element.scrollHeight; });
  await expect(feed).toHaveAttribute("data-following", "true");
  await append("Following again");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await page.screenshot({ path: info.outputPath("live-following.png") });
  await execution.getByRole("button", { name: "Stop execution", exact: true }).click();
  await expect(execution.getByRole("button", { name: "Stop execution", exact: true })).toHaveCount(0);
  await expect(execution.getByRole("button", { name: "Continue execution", exact: true })).toHaveCount(0);
});

test("overview keeps maintenance separate and metric geometry aligned", async ({ page }, info) => {
  await page.addInitScript(() => localStorage.setItem("theme", "dark"));
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: true, status: { uptime: 3673, mind_phase: "idle", message_count: 162 } } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: { pending_messages: [], general_tasks: [], short_term_memory_count: 3, short_term_memory_max: 10, tool_recall: [], tag_activated_tools: [], discovered_tools: [] } }));
  await page.route("**/api/tools/", (route) => route.fulfill({ json: [{ name: "inspect_service", enabled: true }] }));
  await page.route("**/api/status/components", (route) => route.fulfill({ json: { structured: { ready: true, llm: { impl: "LLMManager", model: "review-model" }, storage: { impl: "DataCenter", sqlite: "ready" }, tools: { total: 913, enabled: 858, by_source: { core: 20, entity: 838 } } } } }));
  await page.route("**/api/mcp/", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/status/services", (route) => route.fulfill({ json: { services: [] } }));
  await page.route("**/api/status/startup", (route) => route.fulfill({ json: { timeline: [] } }));
  await page.route("**/api/status/events", (route) => route.fulfill({ json: { stats: {} } }));
  await page.goto("/webui/dashboard");
  await expect(page.getByRole("button", { name: "Restart Service", exact: true })).toHaveCount(0);
  const cells = page.locator(".dashboard-metrics > div");
  await expect(cells).toHaveCount(4);
  const tops = await cells.evaluateAll((elements) => elements.map((element) => Math.round(element.getBoundingClientRect().top)));
  expect(tops[0]).toBe(tops[1]);
  await page.screenshot({ path: info.outputPath("overview-dark.png") });
  await page.getByRole("button", { name: "Service management", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Service management", exact: true });
  await expect(dialog.getByRole("button", { name: "Restart Service", exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Update, Build & Restart", exact: true })).toBeVisible();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(dialog).toHaveCSS("animation-name", "none");
  await page.screenshot({ path: info.outputPath("overview-maintenance.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("streams through a busy workspace without remounting completed tool results", async ({ page }, info) => {
  await installEventStream(page);
  const now = Date.now() / 1000;
  const runs = Array.from({ length: 20 }, (_, index) => activity(`stress-${index}`, {
    revision: index + 1, kind: "reflection", input: "", actor: `Worker ${index}`, started_at: now + index / 1000,
    entries: [
      ...Array.from({ length: 6 }, (_, step) => ({ id: `tool-${step}`, kind: "tool" as const, ts: now + step + index / 1000,
        name: "inspect_service", arguments: "{}", targets: [], request_id: `request-${index}-${step}`, status: "done" as const,
        result: "Verified service state", duration_ms: 10 })),
      { id: "model", kind: "model", generation: 1, ts: now + 6 + index / 1000, name: `Model ${index}`, status: "running" },
      { id: "thought", kind: "thinking", generation: 1, ts: now + 7 + index / 1000,
        content: "```python\n" + Array.from({ length: 60 }, (_, line) => `check_${line} = ${line}`).join("\n") + "\n```" },
    ],
  }));
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "stress", revision: 20, runs } }));
  await page.goto("/webui/");
  await expect(page.locator(".activity-thought-content")).toHaveCount(20);
  const stableTool = await page.locator(".activity-tool").first().elementHandle();
  const samples: number[] = [];
  for (let index = 0; index < 10; index++) {
    const run = runs[0]!;
    run.revision = 21 + index;
    const thought = run.entries[7];
    if (thought?.kind === "thinking") thought.content = thought.content.replace("\n```", `\n# update ${index}\n` + "```");
    samples.push(await page.evaluate(async (record) => {
      const start = performance.now();
      window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity", data: { epoch: "stress", run: record } } }));
      await new Promise(requestAnimationFrame);
      await new Promise(requestAnimationFrame);
      return performance.now() - start;
    }, run));
  }
  await expect(page.locator('[data-activity-run="stress-0"] .activity-thought-content')).toContainText("# update 9");
  const ordered = [...samples].sort((a, b) => a - b);
  const metrics = { p95: ordered[ordered.length - 1], median: ordered[Math.floor(ordered.length / 2)], samples };
  console.log(`Activity rendering (${info.project.name}): ${JSON.stringify(metrics)}`);
  await info.attach("activity-rendering", { body: JSON.stringify(metrics), contentType: "application/json" });
  expect(metrics.p95).toBeLessThan(250);
  expect(await stableTool?.evaluate((element) => element.isConnected)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});


test("round changes collect child edits, stay lazy, and update without mixing other sessions", async ({ page, isMobile }, info) => {
  await installEventStream(page);
  const root = activity("file-parent", { truncated: true, entries: [
    { id: "f1", ts: 1, kind: "file", path: "src/note.txt", operation: "modified", additions: 1, removals: 1,
      diff: "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n--- old\n\\ No newline at end of file\n+++ new\n\\ No newline at end of file\n" },
  ] });
  const child = activity("file-child", { kind: "delegation", parent_id: root.id, actor: "File reviewer", status: "completed", ended_at: Date.now() / 1000, entries: [
    { id: "f2", ts: 2, kind: "file", path: "old.txt", operation: "created", additions: 1, removals: 0, diff: "@@ -0,0 +1 @@\n+child content\n" },
    { id: "f3", ts: 3, kind: "file", path: "renamed.txt", move_from: "old.txt", operation: "renamed", additions: 0, removals: 0, diff: "" },
    { id: "f4", ts: 4, kind: "file", path: "data.bin", operation: "deleted", binary: true, additions: 0, removals: 0, diff: "" },
  ] });
  const other = activity("other-session", { started_at: root.started_at - 1, source: { ...root.source, target: "other" }, entries: [] });
  let records = [other, root, child];
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "changes", revision: 10, runs: records } }));
  await page.goto("/webui/");
  const trigger = await activityCategory(page, "Round changes");
  await expect(trigger).toContainText("3");
  await expect(page.locator(".activity-changes")).toHaveCount(0);
  const panel = await openActivityDetails(page, "Round changes");
  await expect(panel.locator(".activity-change-toggle")).toHaveCount(3);
  await expect(panel.locator("table")).toHaveCount(0);
  await expect(panel).toContainText("may be incomplete");
  await expect(panel).toContainText("Undo is unavailable");
  await panel.getByRole("button", { name: /src\/note.txt/ }).click();
  await expect(panel.locator("table")).toContainText("-- old");
  await expect(panel.locator("table")).toContainText("++ new");
  await panel.getByRole("button", { name: /renamed.txt/ }).click();
  await expect(panel).toContainText("File reviewer");
  await expect(panel).toContainText("old.txt");
  await expect(panel.locator("table")).toHaveCount(0);
  await panel.locator('button[title="old.txt"]').click();
  await expect(panel.locator("table")).toContainText("child content");
  await panel.getByRole("textbox", { name: "Filter by file path" }).fill("DATA");
  await expect(panel.locator(".activity-change-toggle")).toHaveCount(1);
  await expect(panel.locator("table")).toHaveCount(0);
  await panel.getByRole("button", { name: /data.bin/ }).click();
  await expect(panel).toContainText("Binary file changed");
  await panel.getByRole("textbox", { name: "Filter by file path" }).fill("");
  await panel.getByRole("button", { name: /src\/note.txt/ }).click();
  expect(await panel.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("round-changes.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  await expect(isMobile ? page.getByRole("button", { name: "Execution details", exact: true }) : trigger).toBeFocused();
  await expect(page.locator(".activity-changes")).toHaveCount(0);
  const updated = { ...root, revision: 2, entries: [...root.entries,
    { id: "f5", ts: 5, kind: "file" as const, path: "live.txt", diff: "+live", additions: 1, removals: 0 },
  ] };
  records = [other, updated, child];
  await page.evaluate((run) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity", data: { epoch: "changes", run } } })), updated);
  await activityCategory(page, "Round changes");
  await expect(trigger).toContainText("4");
  if (isMobile) await page.keyboard.press("Escape");
  await page.getByRole("button", { name: /qq · other/ }).click();
  await openActivityDetails(page, "Round changes");
  await expect(panel).toContainText("No file changes recorded");
  await page.keyboard.press("Escape");
  await page.reload();
  await expect(await activityCategory(page, "Round changes")).toBeVisible();
});
