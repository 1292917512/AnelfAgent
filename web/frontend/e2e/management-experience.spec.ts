import AxeBuilder from "@axe-core/playwright";
import { test, expect, mockApi, openWebChat } from "./fixtures";
import type { ConfigMetaItem, PipMirrorInfo, RecallTestResult, ToolItem } from "../src/lib/types";

test("system settings separate the host, command and terminal shells and reveal tool paths", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 800 });
  const path = "/opt/a-very-long-versioned-path-for-a-single-installation/bin/pip";
  await page.route("**/api/system/info", (route) => route.fulfill({ json: {
    system: { os: "Darwin", os_release: "23", architecture: "64bit", processor: "arm64", user: "tester",
      home: "/Users/tester", shell: "fish", command_shell: "sh", terminal_shell: "zsh", cpu_logical: 8,
      cpu_physical: null, disk_used_gb: 50, disk_total_gb: 200 },
    python: { version: "3.12.1", implementation: "CPython", executable: "/opt/env/bin/python",
      in_venv: true, venv_path: "/opt/env" },
    tools: [{ name: "pip", installed: true, version: "pip 25.1", path }, { name: "npm", installed: false }],
  } }));
  await page.goto("/webui/settings?tab=system");
  const shells = { "Host shell": "fish", "Command shell": "sh", "Interactive shell": "zsh" };
  for (const [name, shell] of Object.entries(shells)) {
    await expect(page.getByText(name, { exact: true }).locator("..").getByText(shell, { exact: true })).toBeVisible();
  }
  await expect(page.getByText("8T", { exact: true })).toBeVisible();
  await expect(page.getByText("1 found, 1 not found", { exact: true })).toBeVisible();
  const tool = page.getByText("pip 25.1", { exact: true }).locator("..");
  await tool.getByText("Path", { exact: true }).click();
  await expect(tool.getByText(path, { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("Python settings show the active interpreter and search normalized package names", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 800 });
  const python = "/opt/shared/project with spaces/AnelfAgent/long-environment-directory/bin/python";
  let mirrorCalls = 0;
  await page.route("**/api/system/python", (route) => route.fulfill({ json: {
    current_python: { python_path: python, python_version: "3.12.1", managed_by: "uv",
      venv_active: true, venv_path: "/opt/shared", site_packages: "/opt/shared/lib/site-packages", pip_available: false },
    uv_info: { installed: true, version: "0.10.0" },
  } }));
  await page.route("**/api/system/python/packages", (route) => route.fulfill({ json: [
    { name: "other", version: "2.0" }, { name: "My-Package", version: "1.2.3" },
  ] }));
  await page.route("**/api/system/python/pip-mirror", (route) => {
    mirrorCalls++;
    return route.fulfill({ json: {} });
  });
  await page.goto("/webui/settings?tab=python");
  await expect(page.getByText(python, { exact: true })).toBeVisible();
  await expect(page.getByText("0.10.0", { exact: true })).toBeVisible();
  const input = page.getByRole("searchbox", { name: "Search package names" });
  const list = page.getByRole("list", { name: "Installed Packages" });
  await expect(list.getByRole("listitem")).toHaveCount(2);
  await input.fill("my_package");
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(list).toContainText("1.2.3");
  await input.fill("unknown");
  await expect(page.getByText("No matching packages")).toBeVisible();
  await input.clear();
  await expect(list.getByRole("listitem")).toHaveCount(2);
  expect(mirrorCalls).toBe(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("pip settings distinguish inactive, unavailable and active package indexes", async ({ page }) => {
  await page.route("**/api/system/python", (route) => route.fulfill({ json: {
    current_python: { python_path: "/usr/bin/python3", python_version: "3.12.1", managed_by: "pip",
      venv_active: false, pip_available: true, pip_version: "25.1" },
  } }));
  await page.route("**/api/system/python/packages", (route) => route.fulfill({ json: [] }));
  let index: PipMirrorInfo = { current_mirror: null, index_disabled: true };
  await page.route("**/api/system/python/pip-mirror", (route) => route.fulfill({ json: index }));
  await page.goto("/webui/settings?tab=python");
  const row = page.getByText("pip Mirror", { exact: true }).locator("..");
  await expect(row).toContainText("Disabled");
  index = { current_mirror: "custom", index_url: "https://packages.example.org/simple" };
  await page.reload();
  await expect(row).toContainText("packages.example.org");
  index = { current_mirror: null };
  await Promise.all([page.waitForResponse("**/api/system/python/pip-mirror"), page.reload()]);
  await expect(row).toContainText("—");
});

test("entity reload targets its owning module and keeps failures, filters and narrow layouts usable", async ({ page, isMobile }, info) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 800 });
  let calls = 0;
  let allCalls = 0;
  let version = 1;
  let release = () => {};
  const result = { added: [], removed: [], reloaded: ["demo"], failed: [], total: 2 };
  const tools = () => [{ name: "inspect_service", source: "entity", enabled: true, description: `Inspection implementation ${version}`, tags: [] }];
  await page.route("**/api/tools/grouped", (route) => route.fulfill({ json: [
    { group: "module_alias", reload_module: "demo", description: "Service operations", tools: tools(), enabled_count: 1, total_count: 1, all_enabled: true, any_enabled: true },
    { group: "kernel", description: "Kernel tools", tools: [{ ...tools()[0]!, name: "kernel_inspect" }], enabled_count: 1, total_count: 1, all_enabled: true, any_enabled: true },
  ] }));
  await page.route("**/api/tools/plugins", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/tags/tool", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/tags/unified", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/entities/demo/reload", async (route) => {
    expect(route.request().method()).toBe("POST");
    calls++;
    if (calls === 1) { await route.fulfill({ status: 500, json: { detail: "Reload failed; previous tools retained" } }); return; }
    if (calls === 2) await new Promise<void>((resolve) => { release = resolve; });
    version++;
    await route.fulfill({ json: result });
  });
  await page.route("**/api/tools/reload", (route) => {
    allCalls++;
    return route.fulfill({ json: { ...result, reloaded: [], failed: ["other"] } });
  });
  await page.route("**/api/entities/module_alias", (route) => route.fulfill({ json: {
    name: "inspect_service", group: "module_alias", reload_module: "demo", type: "tool", source: "entity", enabled: true,
    description: "Service operations", config_group: "", tools: tools(), apis: [], providers: [], manifest: {},
  } }));
  await page.goto("/webui/tools?q=inspect");
  const reload = page.getByRole("button", { name: "Reload entity demo", exact: true });
  await expect(reload).toBeVisible();
  await expect(page.getByRole("button", { name: "Reload entity kernel", exact: true })).toHaveCount(0);
  await reload.click();
  await expect(page.getByRole("alert")).toContainText("Reload failed; previous tools retained");
  await expect(page.getByText("Inspection implementation 1", { exact: true }).first()).toBeVisible();
  await reload.click();
  await expect(reload).toHaveAttribute("aria-busy", "true");
  await expect(page.getByRole("button", { name: "Sync all entities", exact: true })).toBeDisabled();
  release();
  await expect(reload).toBeEnabled();
  await expect(page.getByRole("textbox", { name: "Search tool name, description, tags..." })).toHaveValue("inspect");
  await expect(page.getByText("Inspection implementation 2", { exact: true }).first()).toBeVisible();
  expect(allCalls).toBe(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("single-entity-reload.png"), animations: "disabled" });
  await page.getByRole("button", { name: "Sync all entities", exact: true }).click();
  await expect(page.getByText("Some entities failed to reload: other. Check the server logs.", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Open entity details: module_alias", exact: true }).click();
  await expect(page.getByText("Service operations", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Reload entity demo", exact: true }).click();
  await expect.poll(() => calls).toBe(3);
  expect(allCalls).toBe(1);
  await page.getByRole("tab", { name: "Tools", exact: true }).click();
  await expect(page.getByText("Inspection implementation 3", { exact: true })).toBeVisible();
  await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; document.documentElement.classList.add("dark"); });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("entity-detail-reload.png"), animations: "disabled" });
});

test("managed databases show separate engines and route recovery to their shared volume", async ({ page }, info) => {
  let measured = false;
  const forbiddenRequests: string[] = [];
  await page.clock.install();
  await page.route("**/api/database/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace("/api/database", "");
    if (path === "/databases") {
      await route.fulfill({ json: { items: [
        { id: "cognee", name: "Cognee SQLite", description: "Metadata", engine: "sqlite", capabilities: ["browse", "query"], size_bytes: 1024, table_count: 1 },
        { id: "cognee_graph", name: "Ladybug", description: "Graph index", engine: "ladybug", capabilities: [], size_bytes: measured ? 2048 : null, table_count: null },
        { id: "cognee_vector", name: "LanceDB", description: "Vector index", engine: "lancedb", capabilities: [], size_bytes: 4096, table_count: null },
      ].map((entry) => ({ path: "/data/cognee/system/databases", exists: true, external: false, volume_id: "cognee",
        managed_by: "Cognee", management_url: "/memory?tab=cognee", measured_at: measured ? 1700000000 : null, ...entry })) } });
    } else if (path === "/connections") await route.fulfill({ json: { items: [] } });
    else if (path === "/cognee/tables") await route.fulfill({ json: { items: [{ name: "documents", readonly: true, type: "table", virtual: false, shadow: false, row_count: 1, column_count: 1 }] } });
    else if (path === "/cognee/tables/documents/rows") await route.fulfill({ json: {
      items: [{ __rowid__: 1, values: { content: "Retained source" } }], columns: [{ cid: 0, name: "content", type: "TEXT", notnull: false, default: null, pk: false }],
      total: 1, page: 1, page_size: 50, pages: 1, readonly: true,
    } });
    else {
      forbiddenRequests.push(path);
      await route.fulfill({ status: 403, json: { detail: "Unsupported operation" } });
    }
  });
  await page.goto("/webui/data");
  await page.getByRole("button", { name: /^Ladybug/ }).click();
  const graph = page.getByRole("region", { name: "Ladybug", exact: true });
  await expect(graph).toContainText("Not measured");
  await expect(page.getByRole("tab", { name: "Query" })).toHaveCount(0);
  await expect(graph.getByRole("link", { name: "Open Cognee management" })).toHaveAttribute("href", "/webui/memory?tab=cognee");
  await expect(graph.getByRole("link", { name: "View volume backup and recovery" })).toHaveAttribute("href", "/webui/data?tab=volumes&volume=cognee");
  measured = true;
  await page.clock.fastForward(31000);
  await expect(graph).toContainText("2.0 KB");
  await page.getByRole("button", { name: /^LanceDB/ }).click();
  await expect(page.getByRole("region", { name: "LanceDB", exact: true })).toContainText("4.0 KB");
  await page.screenshot({ path: info.outputPath("managed-databases.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole("button", { name: /^Cognee SQLite/ }).click();
  const findTable = page.getByRole("searchbox", { name: "Find a table" });
  await findTable.fill("missing");
  await expect(page.getByText("No matching results", { exact: true })).toBeVisible();
  await findTable.fill("DOC");
  await page.getByRole("button", { name: /documents/ }).click();
  await expect(page).toHaveURL(/[?&]table=documents(?:&|$)/);
  expect(new URL(page.url()).searchParams.get("db")).toBe("cognee");
  await page.reload();
  await expect(page.getByText("Retained source", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Insert row" })).toHaveCount(0);
  expect(forbiddenRequests).toEqual([]);
});

test("recall diagnostics follow current sources without changing the diagnostic or its evidence", async ({ page, context }, info) => {
  const result: RecallTestResult = {
    plan: { queries: ["quiet rooms"], entities: [], node_keys: [], node_labels: [], deep_needed: false, rationale: "" },
    depth: "shallow", cognee: { enabled: false, recall_enabled: false, datasets: [], search_types: [] },
    items: [{ id: "mem:7", source: "memory", content: "Prefers a quiet room", type: "semantic", score: .9,
      tags: ["user:telegram:subject"], dataset: "", path: "", sensitivity: "private", timestamp: 1700000000,
      provenance: { via_note: "memory/events/2026-04-03.md:2", origins: [{ kind: "conversation_summary", scope: "group_qq:source", message_ids: [41, 42] }] },
    }], relations: [], forgotten: [], timings: {},
  };
  let requests = 0;
  await page.route("**/api/memory/recall-test", route => route.fulfill({ json: ++requests === 1 ? { error: "Memory is starting" } : result }));
  await mockApi(context);
  const reads: string[] = [];
  await context.route("**/api/memory/ltm/7/source", route => {
    reads.push(route.request().method());
    return route.fulfill({ json: { status: "active", reference: "mem:12", content: "Now prefers the library",
      version: 2, tags: [], timestamp: 0, provenance: {}, sensitivity: "normal" } });
  });
  await context.route("**/api/memory/timeline?*", route => {
    reads.push(new URL(route.request().url()).searchParams.get("memory_id") ?? "missing");
    return route.fulfill({ json: { items: [], next_cursor: null } });
  });
  await context.route("**/api/memory/files/content?*", route => route.fulfill({ json: { content: "# Plan\nLibrary visit", revision: "r2" } }));
  await page.goto("/webui/memory?tab=recall");
  await page.getByPlaceholder(/Enter query text to test/).fill("quiet rooms");
  await page.getByRole("button", { name: "Run Test", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Memory is starting");
  await page.getByRole("button", { name: "Run Test", exact: true }).click();
  await expect(page.getByText("Prefers a quiet room", { exact: true })).toBeVisible();
  await expect(page.getByText("group_qq:source", { exact: true })).toHaveCount(0);
  const control = page.locator("summary").filter({ hasText: "Attribution & provenance" });
  await control.click();
  await expect(page.getByText("group_qq:source", { exact: true })).toBeVisible();
  await expect(page.getByText(/Source message IDs: 41, 42/)).toBeVisible();
  await page.screenshot({ path: info.outputPath("recall-attribution.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(reads).toEqual([]);
  const [source] = await Promise.all([context.waitForEvent("page"), page.getByRole("link", { name: /source for mem:7/ }).click()]);
  await expect(source.getByText("Now prefers the library")).toBeVisible();
  await expect(source.getByText("mem:7 was merged into mem:12.")).toBeVisible();
  await expect.poll(() => reads).toEqual(["GET", "12"]);
  await source.close();
  const [note] = await Promise.all([context.waitForEvent("page"), page.getByRole("link", { name: /Open note/ }).click()]);
  await expect(note.getByRole("heading", { name: "Current note · line 2" })).toBeVisible();
  await expect(note.locator("pre").filter({ hasText: "Library visit" })).toBeVisible();
  await expect(note.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await note.close();
  await expect(page.getByText("Prefers a quiet room", { exact: true })).toBeVisible();
  await control.click();
  await expect(page.getByText("group_qq:source", { exact: true })).toHaveCount(0);
  await page.goto("/webui/memory?tab=cognee");
  await page.getByRole("button", { name: "Recall validation", exact: true }).click();
  await expect(page.getByRole("checkbox", { name: /cognee search types/i })).toBeChecked();
});

test("document indexing reports partial coverage and allows retry after failure", async ({ page }, info) => {
  await page.route("**/api/memory/health", (route) => route.fulfill({ json: { type_counts: {}, total_memories: 0 } }));
  await page.route("**/api/memory/index/status", (route) => route.fulfill({ json: { files: 3, chunks: 6 } }));
  let release: () => void = () => {};
  const pending = new Promise<void>((resolve) => { release = resolve; });
  let fail = false;
  await page.route("**/api/memory/index/resync?*", async (route) => {
    await pending;
    await route.fulfill({ json: fail ? { error: "Index unavailable" } : { synced: 3, unchanged: 2, removed: 1, failed: 1, chunks: 6 } });
  });
  await page.goto("/webui/memory");
  const sync = page.getByRole("button", { name: "Incremental Sync", exact: true });
  await sync.click();
  await expect(sync).toBeDisabled();
  await expect(page.getByRole("button", { name: "Full Rebuild", exact: true })).toBeDisabled();
  await expect(page.getByRole("status")).toContainText("Synchronizing document index");
  release();
  await expect(page.getByRole("status")).toContainText("Synced 3 · Unchanged 2 · Removed 1 · Failed 1");
  await expect(sync).toBeEnabled();
  await page.screenshot({ path: info.outputPath("document-index-coverage.png") });
  fail = true;
  await sync.click();
  await expect(page.getByRole("alert")).toContainText("Index synchronization failed");
  fail = false;
  await sync.click();
  await expect(page.getByRole("status")).toContainText("Synced 3");
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("temporary memory clearing requires confirmation and preserves pending work", async ({ page }) => {
  let clears = 0;
  let fail = true;
  await page.route("**/api/memory/stm/status", route => route.fulfill({ json: [{ role: "task", content: "Pending work remains" }] }));
  await page.route("**/api/memory/stm", route => {
    if (route.request().method() === "DELETE") {
      clears++;
      return route.fulfill({ status: fail ? 503 : 200, json: fail ? { detail: "Memory busy" } : { cleared: 1 } });
    }
    return route.fulfill({ json: fail ? [{ content: "Temporary note", role: "memory" }] : [] });
  });
  await page.goto("/webui/memory?tab=stm");
  const clear = page.getByRole("button", { name: "Clear", exact: true });
  await clear.click();
  const dialog = page.getByRole("dialog", { name: "Clear", exact: true });
  await expect(dialog).toContainText("Pending tasks and analysis are retained");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(clear).toBeFocused();
  expect(clears).toBe(0);
  await clear.click();
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Memory busy");
  fail = false;
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(clear).toBeDisabled();
  await expect(page.getByText("Pending work remains", { exact: true })).toBeVisible();
  expect(clears).toBe(2);
});

test("goal forms fit narrow screens and share keyboard-accessible switches", async ({ page, isMobile }) => {
  await page.route("**/api/memory/goals?*", route => route.fulfill({ json: { goals: [] } }));
  await page.goto("/webui/memory?tab=goals");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  const recurring = page.getByRole("switch", { name: "Recurring", exact: true });
  await recurring.press("Space");
  await expect(recurring).toHaveAttribute("aria-checked", "true");
  await recurring.press("Space");
  await expect(recurring).toHaveAttribute("aria-checked", "false");
  if (isMobile) await page.setViewportSize({ width: 360, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect(page.getByPlaceholder("Goal title")).toBeVisible();
});

test("maintenance confirmations retain their content while exiting and only submit after confirmation", async ({ page }, info) => {
  let rebuilds = 0;
  let vectorRebuilds = 0;
  await page.route("**/api/memory/embedding/rebuild", (route) => {
    vectorRebuilds++;
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/memory/health", (route) => route.fulfill({ json: { type_counts: {}, total_memories: 0 } }));
  await page.route("**/api/memory/index/status", (route) => route.fulfill({ json: {} }));
  await page.route("**/api/memory/index/resync?*", (route) => {
    rebuilds++;
    return route.fulfill({ json: { synced: 0, unchanged: 0, removed: 0, failed: 0, chunks: 0 } });
  });
  await page.goto("/webui/memory");
  await page.evaluate(() => document.addEventListener("animationstart", (event) => {
    if (event instanceof AnimationEvent && event.animationName === "surface-exit" && event.target instanceof HTMLElement) {
      document.documentElement.dataset.lastDialogExit = event.target.textContent ?? "";
    }
  }));
  await page.getByRole("button", { name: "Rebuild all vectors", exact: true }).click();
  const vectors = page.getByRole("dialog", { name: "Rebuild all vectors", exact: true });
  await vectors.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(vectors).toBeHidden();
  await expect.poll(() => page.evaluate(() => document.documentElement.dataset.lastDialogExit)).toContain("Clear the vectors for memories, files, chat history and stickers?");
  expect(vectorRebuilds).toBe(0);
  const trigger = page.getByRole("button", { name: "Full Rebuild", exact: true });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "Full Rebuild", exact: true });
  await expect(dialog).toContainText("This wipes the file index");
  await page.screenshot({ path: info.outputPath("maintenance-confirmation.png"), animations: "disabled" });
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
  expect(rebuilds).toBe(0);
  await trigger.click();
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect.poll(() => rebuilds).toBe(1);
  await expect.poll(() => page.evaluate(() => document.documentElement.dataset.lastDialogExit)).toContain("This wipes the file index");
});

test("tool filters survive navigation and editing failures preserve the draft", async ({ page }, info) => {
  const tools: ToolItem[] = [
    { name: "inspect_service", description: "Inspect service health and summarize recent events.", tags: ["ops", "read"], enabled: true, source: "entity" },
    { name: "restart_service", description: "Restart the service after checking the current state.", tags: ["ops"], enabled: false, source: "entity" },
  ];
  await page.route("**/api/tools/grouped", (route) => route.fulfill({ json: [{ group: "demo", description: "Service operations", tools,
    enabled_count: tools.filter((tool) => tool.enabled).length, total_count: 2, all_enabled: tools.every((tool) => tool.enabled), any_enabled: tools.some((tool) => tool.enabled) }] }));
  await page.route("**/api/tools/plugins", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/tags/tool", (route) => route.fulfill({ json: ["ops", "read"] }));
  await page.route("**/api/tags/unified", (route) => route.fulfill({ json: [{ name: "ops" }, { name: "read" }] }));
  let fail = true;
  await page.route("**/api/tools/inspect_service/meta", (route) => fail
    ? route.fulfill({ status: 503, json: { detail: "Tool metadata storage unavailable" } })
    : route.fulfill({ json: { status: "ok" } }));
  await page.goto("/webui/tools");
  await page.getByRole("combobox", { name: "Tool status" }).selectOption("enabled");
  await page.getByRole("button", { name: "Tags", exact: true }).click();
  await page.getByRole("button", { name: "read", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("heading", { name: "inspect_service", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "restart_service", exact: true })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("tools-filtered.png") });
  const results = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(results.violations.map((item) => ({ id: item.id, targets: item.nodes.map((node) => node.target) }))).toEqual([]);
  await page.getByRole("button", { name: "Open entity details: demo" }).click();
  await page.goBack();
  await expect(page.getByRole("combobox", { name: "Tool status" })).toHaveValue("enabled");
  await expect(page.getByRole("button", { name: "Remove tag: read" })).toBeVisible();
  await page.getByRole("button", { name: "Edit Properties: inspect_service" }).click();
  const dialog = page.getByRole("dialog", { name: "Edit Tool Properties" });
  await dialog.getByRole("textbox", { name: "Tool Description" }).fill("A precise description worth keeping");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("Tool metadata storage unavailable");
  await expect(dialog.getByRole("textbox", { name: "Tool Description" })).toHaveValue("A precise description worth keeping");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(dialog.getByRole("textbox", { name: "Tool Description" })).toHaveValue("A precise description worth keeping");
  fail = false;
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).toBeHidden();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("entity configuration uses registered field types and retries failed saves in place", async ({ page }, info) => {
  await page.addInitScript(() => localStorage.setItem("theme", "dark"));
  const defaults: ConfigMetaItem = { key: "demo_address", description: "Service address", type: "string", value: "https://service.example", default: "", editable: true,
    options: null, advanced: false, min: null, max: null, step: null, unit: "", tag: "", source: "config_manager", value_source: "configured", environment_variable: null };
  const fields: ConfigMetaItem[] = [defaults,
    { ...defaults, key: "demo_mode", description: "Connection mode", type: "enum", value: "auto", default: "auto", options: ["auto", "direct"] },
    { ...defaults, key: "demo_token", description: "Service token", type: "password", value: "abcd****5678" },
    { ...defaults, key: "demo_limit", description: "Request limit", type: "range", value: 10, default: 10, min: 1, max: 50, step: 1 },
  ];
  let enabled = true;
  await page.route("**/api/entities/demo", (route) => route.fulfill({ json: { name: "demo_tool", group: "demo", type: "tool", source: "entity", enabled,
    description: "Registered capabilities and their shared configuration.", manifest: { display_name: "Service operations", version: "", description: "" },
    config_group: "entity/demo", config_items: [], configs: {}, tools: [], providers: [], apis: [] } }));
  await page.route("**/api/entities/demo/enable", async (route) => {
    enabled = !enabled;
    await route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/config/meta", (route) => route.fulfill({ json: { groups: [{ group: "entity/demo", items: fields }] } }));
  let fail = true;
  let writes = 0;
  await page.route("**/api/config/meta/demo_address", async (route) => {
    writes++;
    if (fail) { await route.fulfill({ status: 503, json: { detail: "Configuration storage unavailable" } }); return; }
    const body: { value: string } = route.request().postDataJSON();
    fields[0] = { ...defaults, value: body.value };
    await route.fulfill({ json: { status: "ok", key: defaults.key, value: body.value } });
  });
  await page.goto("/webui/entities/demo?tab=config");
  await expect(page.getByRole("combobox", { name: "Connection mode", exact: true })).toBeVisible();
  await expect(page.getByLabel("Service token", { exact: true })).toHaveAttribute("type", "password");
  await expect(page.getByRole("slider", { name: "Request limit", exact: true })).toBeVisible();
  const address = page.getByRole("textbox", { name: "Service address", exact: true });
  await address.fill("https://new.example");
  await address.press("Tab");
  await expect(page.locator("#config-item-demo_address").getByRole("alert")).toContainText("Configuration storage unavailable");
  await expect(address).toHaveValue("https://new.example");
  fail = false;
  await address.focus();
  await address.press("Enter");
  await expect(address).toBeEnabled();
  await expect(page.locator("#config-item-demo_address").getByRole("alert")).toHaveCount(0);
  expect(writes).toBe(2);
  await page.getByRole("button", { name: "Enabled", exact: true }).click();
  await expect(page.getByRole("button", { name: "Disabled", exact: true })).toBeEnabled();
  await page.screenshot({ path: info.outputPath("entity-config-dark.png") });
  const results = await new AxeBuilder({ page }).include("main").withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(results.violations.map((item) => ({ id: item.id, targets: item.nodes.map((node) => node.target) }))).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("conversation resizing retains the reading anchor and unsent draft", async ({ page, isMobile }, info) => {
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: Array.from({ length: 30 }, (_, index) => ({
    id: index + 1, role: "assistant", ts: 1770000000 + index,
    content: `## Review ${index + 1}\n\nA detailed account of the current operation, the evidence gathered and the next steps. This paragraph should remain readable when the conversation is expanded.\n\n[Open note](./note.txt)`,
  })) }));
  await page.goto("/webui/");
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  const list = chat.locator(".message-list");
  await expect(list.locator("[data-message-key]")).toHaveCount(30);
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Keep this draft while reading");
  await list.evaluate((element) => {
    const row = element.querySelector('[data-message-key="msg-12-assistant"]');
    if (!row) throw new Error("Reading anchor missing");
    element.scrollTop += row.getBoundingClientRect().top - element.getBoundingClientRect().top;
    element.dispatchEvent(new Event("scroll"));
  });
  const anchor = list.locator('[data-message-key="msg-12-assistant"]');
  if (isMobile) {
    await chat.getByRole("button", { name: "Close", exact: true }).click();
    await openWebChat(page);
  } else {
    await chat.getByRole("button", { name: "Expand conversation", exact: true }).click();
    await expect(page.getByRole("region", { name: "Global execution", exact: true })).toHaveCount(0);
    await expect(chat.getByRole("button", { name: "Restore split view", exact: true })).toBeVisible();
  }
  await expect(anchor).toBeInViewport();
  await expect.poll(async () => anchor.evaluate((element) => Math.abs(element.getBoundingClientRect().top - element.closest(".message-list")!.getBoundingClientRect().top))).toBeLessThan(3);
  await expect(chat.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep this draft while reading");
  await page.screenshot({ path: info.outputPath("conversation-reading.png") });
  if (!isMobile) {
    await chat.getByRole("button", { name: "Restore split view", exact: true }).click();
    await expect(anchor).toBeInViewport();
    await expect(page.getByRole("region", { name: "Global execution", exact: true })).toBeVisible();
  }
});
