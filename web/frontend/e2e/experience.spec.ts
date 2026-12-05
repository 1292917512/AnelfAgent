import { test, expect, openWebChat } from "./fixtures";
import type { WorkflowDefinition, WorkflowRun, WorkflowSpec } from "../src/lib/types";

test("history outages remain retryable without presenting a false empty conversation", async ({ page }) => {
  let unavailable = true;
  await page.route("**/api/chat/history*", (route) => {
    return unavailable ? route.fulfill({ status: 503, json: { detail: "History temporarily unavailable" } })
      : route.fulfill({ json: [{ id: 1, role: "assistant", content: "Recovered history", ts: 1 }] });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await expect(page.getByRole("alert")).toContainText("History temporarily unavailable");
  unavailable = false;
  await page.getByRole("alert").getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByText("Recovered history", { exact: true })).toBeVisible();
  await expect(page.getByRole("alert")).not.toBeVisible();
});

test("late initial history never replaces a newly submitted message", async ({ page }) => {
  let release!: () => void;
  const ready = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/chat/history*", async (route) => {
    await ready;
    await route.fulfill({ json: [{ id: 1, role: "assistant", content: "Earlier context", ts: 1 }] });
  });
  await page.route("**/api/chat/send", (route) => route.fulfill({ json: { ok: true } }));
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("New message during loading");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText("Submitted", { exact: true })).toBeVisible();
  release();
  await expect(page.getByText("Earlier context", { exact: true })).toBeVisible();
  await expect(page.getByText("New message during loading", { exact: true })).toBeVisible();
});

test("file conflicts show both versions and use the latest revision only after explicit replacement", async ({ page }) => {
  let version = "v1";
  let content = "Original file";
  let writes = 0;
  await page.route("**/api/workspace/file*", async (route) => {
    if (route.request().method() === "PUT") {
      writes++;
      const body = route.request().postDataJSON() as { content: string; expected_version: string };
      if (writes === 1) {
        version = "external-v2"; content = "External edit";
        await route.fulfill({ status: 409, json: { detail: "Changed on disk" } }); return;
      }
      expect(body.expected_version).toBe("external-v2");
      content = body.content; version = "v3";
    }
    await route.fulfill({ json: { path: "note.txt", name: "note.txt", version, content, size: content.length, modified: 0, binary: false, truncated: false } });
  });
  await page.goto("/webui/");
  await page.getByRole("button", { name: "Workspace files", exact: true }).click();
  await page.getByRole("treeitem").filter({ hasText: "note.txt" }).click();
  await expect(page.locator(".cm-content")).toHaveText("Original file");
  await page.locator(".cm-content").click();
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.insertText("Local draft");
  await expect(page.locator(".cm-content")).toHaveText("Local draft");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "File changed on disk" });
  await expect(dialog.getByText("Local draft", { exact: true }).last()).toBeVisible();
  await expect(dialog.getByText("External edit", { exact: true })).toBeVisible();
  expect(writes).toBe(1);
  await dialog.getByRole("button", { name: "Replace with local draft", exact: true }).click();
  await expect(dialog).not.toBeVisible();
  expect(writes).toBe(2);
  await expect(page.locator(".cm-content")).toHaveText("Local draft");
  await expect(page.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
});

test("skills protect editor drafts and keep failed saves visible", async ({ page }) => {
  const skill = { name: "research", description: "Research carefully", content: "Original instructions", trigger_patterns: ["research"],
    state: "active", use_count: 4, match_count: 7, patch_count: 1, pinned: false, embedded: null, created_by: "user", rationale: "", merged_into: "", mcp_servers: [] };
  await page.route("**/api/skills/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/research") && route.request().method() === "PUT") return route.fulfill({ status: 503, json: { detail: "Skill storage unavailable" } });
    if (path.endsWith("/research")) return route.fulfill({ json: skill });
    if (path.endsWith("/health")) return route.fulfill({ json: { counts: { active: 1, stale: 0, archived: 0, pinned: 0 }, capacity_reference: 100,
      zero_engagement: [], high_match_low_use: [], trigger_collisions: {}, parse_errors: {} } });
    return route.fulfill({ json: [skill] });
  });
  await page.goto("/webui/skills");
  await page.getByRole("button", { name: /research Research carefully/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Edit · research" });
  await dialog.getByRole("textbox", { name: "Content (Markdown)", exact: true }).fill("Unsaved instructions");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(dialog.getByRole("textbox", { name: "Content (Markdown)", exact: true })).toHaveValue("Unsaved instructions");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Skill storage unavailable");
  await expect(dialog.getByRole("textbox", { name: "Content (Markdown)", exact: true })).toHaveValue("Unsaved instructions");
});

test("workflow completion fetches final output and revision brings back the full specification", async ({ page }) => {
  let finished = false;
  let detailReads = 0;
  const spec = { name: "Research report", steps: [{ key: "research", kind: "ask", goal: "Research topic" }, { key: "summary", kind: "ask", goal: "Summarize", depends_on: ["research"] }] };
  const run = () => ({ run_id: "run-a", name: spec.name, status: finished ? "completed" : "running", running: !finished, created_at: 1700000000 });
  await page.route("**/api/workflow/runs*", (route) => route.fulfill({ json: { runs: [run()] } }));
  await page.route("**/api/workflow/runs/run-a", async (route) => {
    detailReads++;
    await route.fulfill({ json: { run: run(), spec, events: [], events_truncated: false,
      nodes: finished ? spec.steps.map((step) => ({ key: step.key, kind: "ask", ordinal: 1, status: "completed", result: step.key === "summary" ? "Full final report" : "Research findings", error: "", usage: null, delegation_id: "", created_at: 1, updated_at: 2 })) : [] } });
  });
  await page.goto("/webui/workflow?run=run-a");
  await expect(page.getByText("Waiting for dependencies", { exact: true })).toHaveCount(2);
  finished = true;
  await expect(page.getByText("2 / 2 steps completed", { exact: true })).toBeVisible({ timeout: 12000 });
  expect(detailReads).toBeGreaterThan(1);
  await page.locator("summary").filter({ hasText: "summary" }).first().click();
  await expect(page.getByText("Full final report", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Revise & restart", exact: true }).click();
  await page.getByRole("button", { name: "Edit full JSON", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Workflow specification", exact: true })).toHaveValue(JSON.stringify(spec, null, 2));
});

test("workflow definitions can be saved, edited, run repeatedly and deleted independently of history", async ({ page }) => {
  let definition: WorkflowDefinition | null = null;
  let runs: WorkflowRun[] = [];
  const snapshots = new Map<string, WorkflowSpec>();
  let rejectDelete = true;
  await page.route("**/api/workflow/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    if (path.endsWith("/definitions") && method === "GET") return route.fulfill({ json: { definitions: definition ? [definition] : [] } });
    if (path.endsWith("/definitions") && method === "POST" || path.endsWith("/definitions/saved") && method === "PUT") {
      const { spec } = route.request().postDataJSON() as { spec: WorkflowSpec };
      definition = { workflow_id: "saved", name: spec.name, spec, created_at: 1, updated_at: 2 };
      return route.fulfill({ json: definition });
    }
    if (path.endsWith("/definitions/saved")) {
      if (method === "DELETE") { definition = null; return route.fulfill({ json: { ok: true } }); }
      return route.fulfill({ json: definition });
    }
    if (path.endsWith("/runs") && method === "POST") {
      expect(route.request().postDataJSON()).toEqual({ workflow_id: "saved" });
      if (!definition) throw new Error("Definition missing");
      const run: WorkflowRun = { run_id: `run-${runs.length + 1}`, name: definition.name, status: "completed", running: false, created_at: 1 };
      snapshots.set(run.run_id, structuredClone(definition.spec)); runs.push(run);
      return route.fulfill({ json: run });
    }
    if (path.endsWith("/runs/cleanup")) {
      expect(route.request().postDataJSON()).toEqual({ days: 0, include_stopped: false });
      const deleted = runs.length; runs = []; return route.fulfill({ json: { ok: true, deleted } });
    }
    if (path.endsWith("/runs")) return route.fulfill({ json: { runs } });
    const run = runs.find((item) => path.endsWith(`/runs/${item.run_id}`));
    if (run && method === "DELETE") {
      if (rejectDelete) { rejectDelete = false; return route.fulfill({ status: 400, json: { detail: "Source still needed" } }); }
      runs = runs.filter((item) => item !== run); return route.fulfill({ json: { ok: true } });
    }
    if (run) return route.fulfill({ json: { run, spec: snapshots.get(run.run_id), nodes: [], events: [], events_truncated: false } });
    return route.fulfill({ status: 404, json: { detail: "Missing workflow" } });
  });
  const spec: WorkflowSpec = { name: "Reusable report", steps: [{ key: "research", kind: "ask", goal: "Original goal", retries: 2, timeout: 30 }] };
  await page.goto("/webui/workflow");
  await page.getByRole("button", { name: "New definition", exact: true }).click();
  await page.getByRole("textbox", { name: "Workflow name", exact: true }).fill(spec.name);
  await page.getByRole("button", { name: "Add step", exact: true }).click();
  await page.getByRole("textbox", { name: "Step key", exact: true }).fill("research");
  const mode = page.getByRole("combobox", { name: "Execution mode", exact: true });
  await mode.selectOption("tool");
  await page.getByRole("textbox", { name: "Tool name", exact: true }).fill("generate_report");
  const completion = page.getByRole("combobox", { name: "Tool step completes on", exact: true });
  await expect(completion).toHaveValue("result");
  await completion.selectOption("accepted");
  await page.getByRole("button", { name: "Edit full JSON", exact: true }).click();
  const draft = page.getByRole("textbox", { name: "Workflow specification", exact: true });
  expect(JSON.parse(await draft.inputValue()).steps[0].completion).toBe("accepted");
  await page.getByRole("button", { name: "Switch to form", exact: true }).click();
  await expect(completion).toHaveValue("accepted");
  await mode.selectOption("ask");
  await page.getByRole("textbox", { name: "Step goal", exact: true }).fill("Original goal");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("heading", { name: spec.name, exact: true })).toBeVisible();
  expect(runs).toHaveLength(0);
  expect(definition).not.toHaveProperty("spec.steps.0.completion");
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  spec.steps = spec.steps.map((step) => ({ ...step, goal: "Edited goal" }));
  await page.getByRole("button", { name: "Edit full JSON", exact: true }).click();
  const json = page.getByRole("textbox", { name: "Workflow specification", exact: true });
  await json.fill('{"steps":');
  await page.getByRole("button", { name: "Switch to form", exact: true }).click();
  await expect(json).toHaveValue('{"steps":');
  await json.fill(JSON.stringify(spec));
  await page.getByRole("button", { name: "Switch to form", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Step goal", exact: true })).toHaveValue("Edited goal");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByText("Edited goal", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Runs", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("button", { name: "Delete run", exact: true })).toBeVisible();
  expect(snapshots.get("run-1")?.steps[0]).toMatchObject({ retries: 2, timeout: 30, goal: "Edited goal" });
  await page.getByRole("tab", { name: "Definitions", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Definitions", exact: true })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("button", { name: /Reusable report/ }).click();
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await expect.poll(() => runs.length).toBe(2);
  await expect(page.getByRole("tab", { name: "Runs", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/run=run-2/);
  await expect(page.getByText("run-2", { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Definitions", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Definitions", exact: true })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("button", { name: /Reusable report/ }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(page.getByText("No saved workflows", { exact: true })).toBeVisible();
  expect(runs).toHaveLength(2);
  await page.getByRole("tab", { name: "Runs", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Runs", exact: true })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("button", { name: /run-1/ }).click();
  await page.getByRole("button", { name: "Delete run", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Delete run", exact: true });
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Source still needed");
  expect(runs).toHaveLength(2);
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(dialog).not.toBeVisible();
  await expect(page.getByRole("button", { name: /run-1/ })).not.toBeVisible();
  await page.getByRole("button", { name: "Clean up history", exact: true }).click();
  await page.getByRole("spinbutton").fill("0");
  await page.getByRole("button", { name: "Permanently clean up", exact: true }).click();
  await expect(page.getByRole("status")).toHaveText("Deleted 1 run records");
  await expect(page.getByText("No workflow runs yet", { exact: true })).toBeVisible();
});

test("message context can be inspected and excluded without hiding the submitted message", async ({ page }) => {
  await page.route("**/api/chat/send", (route) => route.fulfill({ json: { ok: true } }));
  await page.goto("/webui/");
  await page.getByRole("button", { name: "Workspace files", exact: true }).click();
  await page.getByRole("treeitem").filter({ hasText: "note.txt" }).click();
  await expect(page.locator(".cm-content")).toHaveText("workspace content");
  await page.getByRole("button", { name: "Collapse panel (tabs kept)", exact: true }).click();
  await openWebChat(page);
  const context = page.getByRole("checkbox", { name: "Include workspace context", exact: true });
  await expect(context).toBeChecked();
  await context.uncheck();
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Check this");
  const request = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith("/chat/send"));
  await page.getByRole("button", { name: "Send", exact: true }).click();
  expect((await request).postDataJSON().workspace_context).toBeUndefined();
  await expect(page.getByText("Submitted", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Copy to draft (original kept)", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Check this");
  await expect(page.getByText("Submitted", { exact: true })).toBeVisible();
});

test("workflow step edits keep dependencies and typed tool arguments through both editors", async ({ page }) => {
  await page.goto("/webui/workflow");
  await page.getByRole("button", { name: "New definition", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox", { name: "Workflow name", exact: true }).fill("Build report");
  const add = dialog.getByRole("button", { name: "Add step", exact: true });
  await add.click();
  await add.click();
  const first = dialog.getByRole("group", { name: "Step 1", exact: true });
  const second = dialog.getByRole("group", { name: "Step 2", exact: true });
  await first.getByRole("button", { name: "Step 1", exact: true }).click();
  await first.getByRole("textbox", { name: "Step goal" }).fill("Prepare input");
  await second.getByRole("button", { name: "Step 2", exact: true }).click();
  await second.getByRole("checkbox", { name: "step1" }).check();
  await first.getByRole("button", { name: "Step 1", exact: true }).click();
  await first.getByRole("textbox", { name: "Step key" }).fill("");
  await first.getByRole("textbox", { name: "Step key" }).fill("prepare");
  await second.getByRole("button", { name: "Step 2", exact: true }).click();
  await expect(second.getByRole("checkbox", { name: "prepare" })).toBeChecked();
  await second.getByRole("combobox", { name: "Execution mode" }).selectOption("tool");
  await second.getByRole("textbox", { name: "Tool name" }).fill("format_report");
  const args = second.getByRole("textbox", { name: "Tool arguments (JSON object)" });
  await args.fill('{"count":');
  await expect(dialog.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await args.fill('{"count":2,"titles":["one","two"]}');
  await dialog.getByRole("button", { name: "Edit full JSON", exact: true }).click();
  const spec: WorkflowSpec = JSON.parse(await dialog.getByRole("textbox", { name: "Workflow specification" }).inputValue());
  expect(spec.steps[1]).toMatchObject({ kind: "tool", depends_on: ["prepare"], tool: "format_report", args: { count: 2, titles: ["one", "two"] } });
  await dialog.getByRole("button", { name: "Switch to form", exact: true }).click();
  await second.getByRole("button", { name: "Step 2", exact: true }).click();
  await expect(second.getByRole("checkbox", { name: "prepare" })).toBeChecked();
});
