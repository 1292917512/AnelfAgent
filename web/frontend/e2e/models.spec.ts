import { test, expect } from "./fixtures";
import AxeBuilder from "@axe-core/playwright";
import type { ModelConfig, ModelPriorityItem, ProviderConfig } from "../src/lib/types";

const provider: ProviderConfig = { id: "demo", name: "Demo provider", base_url: "https://example.test/v1",
  api_key: "masked-key", api_type: "openai", proxy_mode: "system", media_protocol: "", model_count: 1 };
const model: ModelConfig = { id: "demo-model", name: "", model: "remote-model", enabled: true, is_default: true, model_types: ["chat"],
  supports_vision: false, supports_video: false, supports_tools: true, supports_forced_tool_choice: true, supports_reasoning: false,
  vision_format: "base64", temperature: null, top_p: null, max_tokens: null, frequency_penalty: 0, presence_penalty: 0,
  timeout: 60, request_params: {}, extra_body: {}, extra_headers: {}, chat_protocol: "chat_completions", builtin_tools: [],
  input_cost: null, output_cost: null, context_window: 16000 };
const item = (id: string, is_default = false): ModelPriorityItem => ({ id, model: id, provider_id: "demo", provider_name: "Demo provider",
  enabled: true, is_default, supports_tools: true, supports_vision: false, supports_reasoning: true, api_type: "openai",
  input_cost: null, output_cost: null, context_window: 16000 });

test.beforeEach(async ({ page }) => {
  await page.route("**/api/models/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/models/model-info/batch") { await route.fulfill({ json: { info: {} } }); return; }
    if (route.request().method() !== "GET") { await route.fulfill({ json: { status: "ok", result: "Connected" } }); return; }
    const responses: Record<string, unknown> = {
      "/api/models/providers": [provider], "/api/models/providers/demo/models": [model],
      "/api/models/providers/demo/remote-models": { models: [{ id: "remote-model" }, { id: "other-model" }] },
      "/api/models/api-types": { api_types: [{ value: "openai", group: "common", default_base_url: "" }] },
      "/api/models/model-types": { types: ["chat", "asr", "tts", "realtime"] },
      "/api/models/media-protocols": { protocols: [
        { value: "openai", capabilities: ["asr", "tts", "image", "video"] },
        { value: "dashscope", capabilities: ["asr", "image", "tts", "video"] },
      ] },
      "/api/models/priorities": { chat: [item("alpha", true), item("beta-search")] },
    };
    await route.fulfill({ json: responses[path] ?? {} });
  });
});

test("temperature declarations are opt-in and a fixed provider cannot be overridden", async ({ page }) => {
  const entries = [
    { ...model, temperature_capability: { state: "unknown", configurable: true } },
    { ...model, id: "fixed", temperature_capability: { state: "fixed", configurable: false, fixed: 1 } },
  ];
  await page.route("**/api/models/providers/demo/models", route => route.fulfill({ json: entries }));
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  const dialog = page.getByRole("dialog", { name: /Edit Model Config/ });
  await page.getByRole("button", { name: /^fixed/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  await expect(dialog.getByText("The provider fixes temperature at 1.")).toBeVisible();
  await expect(dialog.getByLabel("temperature", { exact: true })).toHaveCount(0);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  await dialog.getByLabel("Temperature support").selectOption("adjustable");
  await dialog.getByRole("slider", { name: "Model temperature" }).press("Home");
  const request = page.waitForRequest(req => req.url().endsWith("/models/config/model?model_id=demo-model") && req.method() === "PUT");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  expect((await request).postDataJSON()).toMatchObject({ temperature_mode: "adjustable", temperature: 0 });
});

test("a model can be copied under a new name without re-entering its settings", async ({ page }) => {
  const records = ["team/source", "team/source-copy"].map(id => ({ ...model, id, name: id }));
  await page.route("**/api/models/providers/demo/models", route => route.fulfill({ json: records }));
  await page.route("**/api/models/config/rename?*", async route => {
    const sourceId = new URL(route.request().url()).searchParams.get("model_id");
    const source = records.find(m => m.id === sourceId);
    if (source) source.id = source.name = route.request().postDataJSON().new_id;
    await route.fulfill({ json: { ok: !!source } });
  });
  const requests: unknown[] = [];
  await page.route("**/api/models/providers/demo/models/copy", async route => {
    const body = route.request().postDataJSON();
    requests.push(body);
    if (body.new_id === "occupied") return route.fulfill({ status: 409, json: { detail: "duplicate" } });
    records.splice(1, 0, { ...model, id: body.new_id, name: body.new_id, model: body.model ?? model.model });
    await route.fulfill({ json: { id: body.new_id, status: "ok" } });
  });
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  const trigger = page.getByRole("button", { name: "Copy team/source", exact: true });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "Copy model", exact: true });
  const name = dialog.getByRole("textbox", { name: "New configuration name" });
  const remote = dialog.getByRole("textbox", { name: "Model Name (API model)" });
  const submit = dialog.getByRole("button", { name: "Create copy" });
  await expect(name).toHaveValue("team/source-copy-2");
  await expect(remote).toHaveValue("remote-model");
  await name.fill("team/source");
  await expect(submit).toBeDisabled();
  await name.fill("occupied");
  await submit.click();
  await expect(dialog.getByRole("alert")).toContainText("already in use");
  await expect(name).toHaveValue("occupied");
  await name.fill("新配置");
  await name.press("Enter");
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Copy 新配置", exact: true })).toBeVisible();
  await trigger.click();
  await name.fill("another-remote");
  await remote.fill("org/Other-Model");
  await submit.click();
  await expect(dialog).toHaveCount(0);
  expect(requests).toEqual([
    { source_id: "team/source", new_id: "occupied" },
    { source_id: "team/source", new_id: "新配置" },
    { source_id: "team/source", new_id: "another-remote", model: "org/Other-Model" },
  ]);
  await page.getByRole("button", { name: "Rename configuration", exact: true }).click();
  const rename = page.getByRole("dialog", { name: "Rename configuration", exact: true });
  const renameField = rename.getByRole("textbox", { name: "New configuration name" });
  await expect(renameField).toHaveValue("another-remote");
  await renameField.fill("org/renamed");
  await rename.getByRole("button", { name: "Save", exact: true }).click();
  await expect(rename).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Copy org/renamed", exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("provider display order supports cancellation, concurrent edits and refresh", async ({ page }) => {
  let ids = ["alpha", "beta", "gamma"];
  let writes = 0;
  await page.route("**/api/models/providers/demo/models", route =>
    route.fulfill({ json: ids.map(id => ({ ...model, id, name: id })) }));
  await page.route("**/api/models/providers/demo/model-order", async route => {
    const body = route.request().postDataJSON();
    if (++writes === 1) {
      ids.push("delta");
      return route.fulfill({ status: 409, json: { detail: "stale" } });
    }
    expect(body.expected).toEqual(ids);
    ids = body.model_ids;
    await route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("searchbox", { name: "Search", exact: true }).fill("beta");
  const trigger = page.getByRole("button", { name: "Reorder models", exact: true });
  const dialog = page.getByRole("dialog", { name: "Reorder models", exact: true });
  const moveUp = dialog.getByRole("button", { name: "Move beta up" });
  await trigger.click();
  await moveUp.click();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(writes).toBe(0);
  await trigger.click();
  await moveUp.click();
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("latest order");
  await expect(dialog.getByRole("listitem")).toHaveCount(4);
  await expect(dialog.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await moveUp.click();
  await expect(moveUp).toBeDisabled();
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(ids).toEqual(["beta", "alpha", "gamma", "delta"]);
  await page.reload();
  await trigger.click();
  await expect(dialog.getByRole("listitem")).toHaveText(ids);
  const handle = dialog.getByRole("button", { name: "Drag delta", exact: true });
  await handle.scrollIntoViewIfNeeded();
  await handle.focus();
  await handle.press("Space");
  await expect(handle).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("status").filter({ hasText: "Position 4 of 4" })).toBeAttached();
  await handle.press("ArrowUp");
  await expect(page.getByRole("status").filter({ hasText: "Position 3 of 4" })).toBeAttached();
  await handle.press("Space");
  await expect(dialog.getByRole("listitem")).toHaveText(["beta", "alpha", "delta", "gamma"]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("model management saves fallback for the selected type", async ({ page }) => {
  const enabled: Record<string, boolean> = { chat: true, image_gen: false };
  await page.route("**/api/config/meta", (route) => route.fulfill({ json: { groups: [{
    group: "models/fallback",
    items: Object.entries(enabled).map(([tag, value]) => ({ tag, value, key: `model_fallback_${tag}`, editable: true })),
  }] } }));
  await page.route("**/api/config/meta/model_fallback_*", (route) => {
    const kind = new URL(route.request().url()).pathname.slice("/api/config/meta/model_fallback_".length);
    enabled[kind] = route.request().postDataJSON().value;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/models");
  await page.getByRole("tab", { name: "Model Management" }).click();
  const toggle = page.getByRole("switch", { name: "Try the next model on failure" });
  await expect(toggle).toBeChecked();
  await page.getByRole("button", { name: /Image Generation/ }).click();
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await expect(toggle).toBeChecked();
  await page.getByRole("button", { name: /^Chat\s*\(/ }).click();
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  await page.reload();
  await page.getByRole("tab", { name: "Model Management" }).click();
  await expect(toggle).not.toBeChecked();
  await page.getByRole("button", { name: /Image Generation/ }).click();
  await expect(toggle).toBeChecked();
});

test("missing chat models guide to setup and the guide disappears after a model is added", async ({ page }, info) => {
  let configured = false;
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: configured ? { chat: [item("first-chat-model", true)] } : {} }));
  await page.route("**/api/models/providers", (route) => route.fulfill({ json: [{ ...provider, model_count: configured ? 1 : 0 }] }));
  await page.route("**/api/models/providers/demo/models", async (route) => {
    if (route.request().method() === "POST") {
      configured = true;
      await route.fulfill({ json: { ...model, id: "first-chat-model" } });
    } else await route.fulfill({ json: configured ? [{ ...model, id: "first-chat-model" }] : [] });
  });
  await page.goto("/webui/");
  const guide = page.getByRole("complementary", { name: "Set up a chat model" });
  await expect(guide).toBeVisible();
  expect((await new AxeBuilder({ page }).include("aside[aria-labelledby]").analyze()).violations).toEqual([]);
  await page.screenshot({ path: info.outputPath("model-setup-guide.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await guide.getByRole("link", { name: "Configure models" }).click();
  await expect(page).toHaveURL(/\/webui\/models$/);
  await expect(guide).toHaveCount(0);
  await expect(page.getByRole("tab", { name: "Model Config", exact: true })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: "Manual Add", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Add Model Manually", exact: true });
  await dialog.getByRole("textbox", { name: "Model ID", exact: true }).fill("first-chat-model");
  await dialog.getByRole("button", { name: "Create", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await page.goBack();
  await expect(page.getByRole("button", { name: /Demo provider/ })).toBeVisible();
  const refreshed = page.waitForResponse("**/api/models/priorities");
  await page.goBack();
  await refreshed;
  await expect(guide).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("manual model dialog aligns actions and animates guarded close and successful save", async ({ page, isMobile }, info) => {
  await page.goto("/webui/models");
  await page.evaluate(() => document.addEventListener("animationstart", (event) => {
    if (event instanceof AnimationEvent && event.animationName === "surface-exit" && event.target instanceof HTMLElement) {
      document.documentElement.dataset.dialogExits = (document.documentElement.dataset.dialogExits ?? "") + event.target.textContent;
    }
  }));
  await page.getByRole("button", { name: /Demo provider/ }).click();
  const trigger = page.getByRole("button", { name: "Manual Add", exact: true });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "Add Model Manually", exact: true });
  await dialog.getByRole("textbox", { name: "Model ID", exact: true }).fill("draft-model");
  const actions = dialog.locator(".dialog-actions > button");
  const boxes = await actions.evaluateAll((buttons) => buttons.map((button) => {
    const { x, y, width, height } = button.getBoundingClientRect();
    return { x, y, width, height };
  }));
  expect(boxes).toHaveLength(2);
  expect(boxes[0]!.y).toBeCloseTo(boxes[1]!.y, 0);
  expect(boxes[0]!.height).toBe(boxes[1]!.height);
  expect(boxes[0]!.height).toBeGreaterThanOrEqual(isMobile ? 44 : 40);
  expect(boxes[0]!.x + boxes[0]!.width).toBeLessThan(boxes[1]!.x);
  await page.screenshot({ path: info.outputPath("manual-model-actions.png"), animations: "disabled" });
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  const confirmation = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await confirmation.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(dialog.getByRole("textbox", { name: "Model ID", exact: true })).toHaveValue("draft-model");
  await expect(dialog.getByRole("button", { name: "Cancel", exact: true })).toBeFocused();
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await confirmation.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
  await expect.poll(() => page.evaluate(() => document.documentElement.dataset.dialogExits)).toContain("Add Model Manually");
  await trigger.click();
  await expect(dialog.getByRole("textbox", { name: "Model ID", exact: true })).toHaveValue("");
  await dialog.getByRole("textbox", { name: "Model ID", exact: true }).fill("saved-model");
  await dialog.getByRole("button", { name: "Chat", exact: true }).click();
  await dialog.getByRole("button", { name: "Speech Recognition", exact: true }).click();
  await dialog.getByRole("combobox", { name: /Media Protocol/i }).selectOption({ label: "openai" });
  const createRequest = page.waitForRequest((request) =>
    request.method() === "POST" && new URL(request.url()).pathname === "/api/models/providers/demo/models");
  await dialog.getByRole("button", { name: "Create", exact: true }).click();
  expect((await createRequest).postDataJSON()).toMatchObject({ model_types: ["asr"], media_protocol_override: "openai" });
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await trigger.click();
  await expect(dialog).toHaveCSS("animation-name", "none");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toBeHidden();
});

test("model picker supports search and keyboard selection inside another dialog", async ({ page }) => {
  await page.goto("/webui/tasks");
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: /Daily review|Edit Task|Edit task/ });
  await dialog.locator("summary").filter({ hasText: "Execution, model and memory settings" }).click();
  const trigger = dialog.getByRole("button", { name: "Select model", exact: true });
  await trigger.click();
  const search = page.getByRole("combobox", { name: "Search models or providers" });
  await search.fill("beta");
  await search.press("ArrowDown");
  await search.press("Enter");
  await expect(trigger).toContainText("beta-search");
  await trigger.click();
  await search.press("Escape");
  await expect(dialog).toBeVisible();
  await expect(trigger).toBeFocused();
});

test("provider edits are guarded and connection tests use the edited URL", async ({ page }) => {
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Provider Config", exact: true });
  await dialog.getByRole("combobox", { name: "Media Protocol", exact: true }).selectOption({ label: "dashscope" });
  await expect(dialog.getByText(/Available for .*Speech Recognition.*Text-to-Speech/i)).toBeVisible();
  await dialog.getByLabel("API URL", { exact: true }).fill("https://changed.example/v1");
  await dialog.getByLabel("Network policy", { exact: true }).selectOption("proxy");
  await expect(dialog.getByRole("link", { name: "Global proxy and routing rules" })).toHaveAttribute("href", "/webui/config?key=proxy_enabled");
  const request = page.waitForRequest((item) => item.url().endsWith("/models/test") && item.method() === "POST");
  await dialog.getByRole("button", { name: "Test", exact: true }).click();
  expect((await request).postDataJSON()).toMatchObject({ base_url: "https://changed.example/v1", proxy_mode: "proxy" });
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(dialog.getByLabel("API URL", { exact: true })).toHaveValue("https://changed.example/v1");
  const saved = page.waitForRequest((item) => item.url().endsWith("/models/providers/demo") && item.method() === "PUT");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  expect((await saved).postDataJSON()).toMatchObject({ media_protocol: "dashscope" });
  await expect(dialog).not.toBeVisible();
});

test("custom gateways require an explicit choice of supported reply speeds", async ({ page }, info) => {
  const config = { ...model, speed_configurable: ["fast", "ultrafast"], speed_levels: [], reply_speed: "standard" };
  await page.route("**/api/models/providers/demo/models", route => route.fulfill({ json: [config] }));
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  const dialog = page.getByRole("dialog", { name: /Edit Model Config/ });
  const choice = dialog.getByRole("button", { name: "Fast", exact: true });
  await expect(choice).toHaveCount(0);
  await dialog.getByRole("switch", { name: "Gateway supports Fast", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Standard", exact: true })).toHaveAttribute("aria-pressed", "true");
  await choice.click();
  await expect(dialog.getByRole("button", { name: "Ultrafast", exact: true })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("gateway-speed.png") });
  const saved = page.waitForRequest(req => req.method() === "PUT" && req.url().includes("/config/model?"));
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  expect((await saved).postDataJSON()).toMatchObject({ speed_modes: ["fast"], reply_speed: "fast" });
  await expect(dialog).not.toBeVisible();
});

test("model editor retains changes when saving fails or closing is cancelled", async ({ page }) => {
  let fails = true;
  await page.route("**/api/models/config/model?model_id=demo-model", (route) =>
    fails ? route.fulfill({ status: 500, json: { detail: "Save unavailable" } }) : route.fulfill({ json: { status: "ok" } }));
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  const dialog = page.getByRole("dialog", { name: /Edit Model Config/ });
  const identifier = dialog.getByLabel("Model ID", { exact: true });
  await identifier.fill("changed-model");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByText("Save unavailable")).toBeVisible();
  await expect(identifier).toHaveValue("changed-model");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("button", { name: "Keep editing", exact: true }).click();
  fails = false;
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).not.toBeVisible();
});

for (const browseFirst of [true, false]) test(`remote model cache stays consistent with ${browseFirst ? "browsing" : "editing"} first`, async ({ page }) => {
  if (browseFirst) await page.route("**/api/models/model-info/batch", (route) => route.fulfill({ status: 503, json: { detail: "Metadata unavailable" } }));
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  if (browseFirst) {
    await page.getByRole("button", { name: "Browse Remote Models", exact: true }).click();
    await expect(page.getByText("other-model", { exact: true })).toBeVisible();
  }
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  const dialog = page.getByRole("dialog", { name: /Edit Model Config/ });
  await expect(dialog.getByLabel("Model ID", { exact: true })).toHaveValue("remote-model");
  if (!browseFirst) {
    const response = page.waitForResponse((res) => res.url().endsWith("/remote-models"));
    await dialog.getByRole("button", { name: "Fetch remote models", exact: true }).click();
    await response;
  }
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  if (!browseFirst) await page.getByRole("button", { name: "Browse Remote Models", exact: true }).click();
  await expect(page.getByText("other-model", { exact: true })).toBeVisible();
});

test("model editor offers only verified effort levels and saves the automatic judgment preference", async ({ page }) => {
  const contract = { param: "reasoning_effort", map: { low: "low", high: "high" }, off: "none" };
  let generated = false;
  const requests: unknown[] = [];
  await page.route("**/api/models/providers/demo/models", (route) => route.fulfill({ json: [
    { ...model, supports_reasoning: true, reasoning_testable: true, reasoning_levels: generated ? ["off", "low", "high"] : [],
      thinking: generated ? contract : {}, reply_reasoning_auto_rounds: 5 },
  ] }));
  await page.route("**/api/models/test-reasoning", (route) => {
    requests.push(route.request().postDataJSON());
    if (generated) return route.fulfill({ json: { ok: false, error: "Quota exhausted" } });
    generated = true;
    return route.fulfill({ json: { ok: true, thinking: contract, reasoning_levels: ["off", "low", "high"], reply_reasoning_auto: false } });
  });
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  const editor = page.getByRole("dialog", { name: /Edit Model Config/ });
  const level = editor.getByRole("combobox", { name: "Thinking Level", exact: true });
  const auto = editor.getByRole("switch", { name: "Adjust with the judgment model" });
  await expect(level).toHaveValue("");
  await expect(level.locator('option[value="low"]')).toHaveCount(0);
  await expect(auto).toBeDisabled();
  await expect(level).toBeDisabled();
  await editor.getByRole("button", { name: "Generate contract (uses quota)" }).click();
  await expect(editor.getByText("Contract saved · off · low · high")).toBeVisible();
  await expect(level).toBeEnabled();
  await editor.getByText("Edit contract manually", { exact: true }).click();
  await expect(editor.getByLabel("Thinking Contract JSON")).toHaveValue(JSON.stringify(contract, null, 2));
  await editor.getByRole("button", { name: "Regenerate contract (uses quota)" }).click();
  await expect(editor.getByRole("alert")).toContainText("Quota exhausted");
  expect(requests).toEqual([{ model_id: model.id }, { model_id: model.id, regenerate: true }]);
  await expect(level).toHaveValue("");
  await level.selectOption("low");
  await auto.click();
  const rounds = editor.getByRole("spinbutton", { name: "Automatic rounds per reply" });
  await expect(rounds).toHaveValue("5");
  await rounds.fill("2");
  await editor.getByRole("button", { name: /Advanced request settings/ }).click();
  const cache = editor.getByRole("switch", { name: "Cache the system prompt explicitly" });
  await expect(cache).not.toBeChecked();
  await cache.click();
  const request = page.waitForRequest((req) => req.url().endsWith("/models/config/model?model_id=demo-model") && req.method() === "PUT");
  await editor.getByRole("button", { name: "Save", exact: true }).click();
  const body = (await request).postDataJSON();
  expect(body).toMatchObject({ reasoning_effort: "low", reply_reasoning_auto: true, reply_reasoning_auto_rounds: 2,
    cache_system_prompt: true });
  expect(body).not.toHaveProperty("thinking");
});

test("GLM editing preserves its contract without depending on remote discovery", async ({ page }, testInfo) => {
  const thinking = { param: "reasoning_effort", map: { low: "low", medium: "high", high: "high", xhigh: "max", max: "max" }, off: "low" };
  const glm: ModelConfig = { ...model, model: "glm-5.3", context_window: 1000000,
    supports_reasoning: true, supports_forced_tool_choice: false, chat_protocol: "responses", reasoning_effort: "max", reasoning_levels: ["low", "high", "max"], thinking };
  await page.route("**/api/models/providers/demo/models", (route) => route.fulfill({ json: [glm] }));
  let remoteRequests = 0;
  await page.route("**/api/models/providers/demo/remote-models", (route) => {
    remoteRequests++;
    return route.fulfill({ status: 503, json: { detail: "Discovery unavailable" } });
  });
  await page.route("**/api/models/test-chat", (route) => route.fulfill({ json: { ok: true, ttft_ms: 25, total_ms: 100, output_tokens: 8 } }));
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: /^demo-model/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).last().click();
  const dialog = page.getByRole("dialog", { name: /Edit Model Config/ });
  await expect(dialog.getByLabel("Model ID", { exact: true })).toHaveValue("glm-5.3");
  await expect(dialog.getByLabel("Thinking Level", { exact: true })).toHaveValue("max");
  expect(remoteRequests).toBe(0);
  await page.screenshot({ path: testInfo.outputPath("glm-editor.png"), animations: "disabled" });
  const bounds = await dialog.boundingBox();
  expect(bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  await dialog.getByRole("button", { name: "Fetch remote models", exact: true }).click();
  await expect(dialog.getByText("The remote list is unavailable. You can still edit and save this model.")).toBeVisible();
  await dialog.getByRole("button", { name: /Advanced request settings/ }).click();
  await expect(dialog.getByRole("switch", { name: "Cache the system prompt explicitly" })).toHaveCount(0);
  await dialog.getByLabel("top_p", { exact: true }).fill("2");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog.getByRole("alert")).toContainText("top_p must be between 0 and 1");
  await dialog.getByLabel("top_p", { exact: true }).fill("0.7");
  const request = page.waitForRequest((req) => req.url().endsWith("/models/config/model?model_id=demo-model") && req.method() === "PUT");
  await dialog.getByRole("button", { name: "Save & Test", exact: true }).click();
  const body = (await request).postDataJSON();
  expect(body).not.toHaveProperty("thinking");
  expect(body).toMatchObject({ model: "glm-5.3", context_window: 1000000,
    max_tokens: null, temperature: null, top_p: 0.7, chat_protocol: "responses", reasoning_effort: "max",
    supports_forced_tool_choice: false });
  await expect(dialog.getByText("Test Passed", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).not.toBeVisible();
});


test("provider generation runs only missing enabled chat models with bounded parallelism", async ({ page }) => {
  const candidates = ["a", "b", "c", "d"].map((id) => ({ ...model, id }));
  const records = [...candidates, { ...model, id: "disabled", enabled: false }, { ...model, id: "tts", model_types: ["tts"] },
    { ...model, id: "embed", model_types: ["embedding"] }, { ...model, id: "manual", thinking: { param: "enable_thinking", on: true } }];
  await page.route("**/api/models/providers/demo/models", (route) => route.fulfill({ json: records }));
  const calls: string[] = [];
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/models/test-reasoning", async (route) => {
    const { model_id, provider_id } = route.request().postDataJSON();
    expect(provider_id).toBe("demo");
    calls.push(model_id);
    await pending;
    if (model_id === "c") return route.fulfill({ json: { ok: false, error: "Quota exhausted" } });
    return route.fulfill({ json: { ok: true, thinking: { param: "reasoning_effort", map: { high: "high" } } } });
  });
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  await page.getByRole("button", { name: "Generate missing contracts (4, uses quota)" }).click();
  await expect.poll(() => calls.length).toBe(3);
  await expect(page.getByRole("button", { name: /Testing 0 \/ 4/ })).toBeDisabled();
  release();
  await expect(page.getByRole("status").filter({ hasText: "Contracts saved · 3" })).toBeVisible();
  await page.getByText("Failed · 1").click();
  await expect(page.getByText("c · Quota exhausted")).toBeVisible();
  expect(calls.sort()).toEqual(["a", "b", "c", "d"]);
});

test("ordinary provider switch and deliberate key removal stay separate from model state", async ({ page }) => {
  const saved = { ...provider, provider_enabled: true };
  let failed = true;
  await page.route("**/api/models/providers", route => route.fulfill({ json: [saved] }));
  await page.route("**/api/models/providers/demo", async route => {
    const patch = route.request().postDataJSON();
    if (failed) return route.fulfill({ status: 503, json: { detail: "Connection write failed" } });
    if (patch.provider_enabled !== undefined) {
      expect(patch).toEqual({ provider_enabled: !saved.provider_enabled });
      saved.provider_enabled = patch.provider_enabled;
    } else {
      expect(patch).toMatchObject({ api_key: "", clear_api_key: true });
      saved.api_key = "";
    }
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/models");
  await page.getByRole("button", { name: /Demo provider/ }).click();
  const toggle = page.getByRole("switch", { name: "Enable provider", exact: true });
  await toggle.click();
  await expect(page.getByText("Connection write failed").first()).toBeVisible();
  await expect(toggle).toBeChecked();
  failed = false;
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  const modelToggle = page.getByRole("switch", { name: "Enable demo-model" });
  await expect(modelToggle).toBeChecked();
  await expect(modelToggle).toBeDisabled();
  await toggle.click();
  await expect(modelToggle).toBeEnabled();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Provider Config" });
  await dialog.getByRole("switch", { name: "Clear saved API key" }).click();
  await expect(dialog.getByLabel("API Key", { exact: true })).toBeDisabled();
  const probe = page.waitForRequest(req => req.url().endsWith("/models/test"));
  await dialog.getByRole("button", { name: "Test", exact: true }).click();
  expect((await probe).postDataJSON()).toMatchObject({ api_key: "", provider_id: "" });
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).not.toBeVisible();
  expect(saved.api_key).toBe("");
});

test("failed priority toggle or keyboard reorder restores server order", async ({ page }) => {
  await page.route("**/api/models/config/model?model_id=alpha", route =>
    route.fulfill({ status: 503, json: { detail: "Toggle not saved" } }));
  await page.route("**/api/models/priorities/chat", route =>
    route.fulfill({ status: 503, json: { detail: "Order not saved" } }));
  await page.goto("/webui/models?tab=priorities");
  const toggle = page.getByRole("switch", { name: "Enable alpha" });
  await expect(toggle).toBeChecked();
  await toggle.click();
  await expect(page.getByText("Toggle not saved").first()).toBeVisible();
  await expect(toggle).toBeChecked();
  const from = page.getByRole("button", { name: "Reorder alpha" });
  await from.focus();
  await page.keyboard.press("Space");
  await expect(from).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("status").filter({ hasText: /Draggable item alpha/ })).toHaveCount(1);
  await page.keyboard.press("ArrowDown");
  await expect(page.getByRole("status").filter({ hasText: /droppable area beta-search/ })).toHaveCount(1);
  const request = page.waitForRequest(req => req.url().endsWith("/models/priorities/chat"));
  await page.keyboard.press("Space");
  expect((await request).postDataJSON()).toMatchObject({ model_ids: ["beta-search", "alpha"] });
  await expect(page.getByText("Order not saved").first()).toBeVisible();
  await expect(page.getByRole("button", { name: /^Reorder / }).first()).toHaveAccessibleName("Reorder alpha");
});
