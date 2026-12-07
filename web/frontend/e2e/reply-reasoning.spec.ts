import { test, expect, openWebChat } from "./fixtures";

test("chat overrides stay with their model and do not overwrite global reasoning", async ({ page }) => {
  let current = "first";
  let global = "high";
  let auto = false;
  let rounds = 5;
  const live: unknown[] = [];
  await page.route("**/api/chat/reply-reasoning", (route) => {
    live.push(route.request().postDataJSON());
    return route.fulfill({ json: { ok: true } });
  });
  const sent: unknown[] = [];
  const updates: unknown[] = [];
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: {
    chat: ["first", "second"].map((id) => ({ id, model: id, provider_name: "demo", is_default: current === id,
      enabled: true, supports_tools: true, supports_reasoning: true, reasoning_effort: global,
      reply_reasoning_auto: auto, reply_reasoning_auto_rounds: rounds,
      reasoning_levels: id === "first" ? ["off", "low", "high"] : ["high"] })),
  } }));
  await page.route("**/api/models/config/default", (route) => {
    current = route.request().postDataJSON().model_id;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/models/config/model?*", (route) => {
    const body = route.request().postDataJSON();
    updates.push(body);
    global = body.reasoning_effort ?? global;
    auto = body.reply_reasoning_auto ?? auto;
    rounds = body.reply_reasoning_auto_rounds ?? rounds;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/chat/send", (route) => {
    sent.push(route.request().postDataJSON().reply_reasoning);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const trigger = page.getByRole("button", { name: "Thinking Level", exact: true });
  const local = page.getByLabel("Thinking level for this chat", { exact: true });
  await trigger.click();
  await local.selectOption("off");
  await expect(local).toHaveValue("off");
  expect(live).toEqual([{ chat_id: expect.any(String), model_id: "first", effort: "off" }]);
  expect(updates).toEqual([]);
  await expect(page.getByRole("combobox", { name: "Thinking Level", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /Generate contract/ })).toHaveCount(0);
  const toggle = page.getByRole("switch", { name: "Adjust with Jev" });
  await toggle.click();
  await expect(toggle).toBeChecked();
  await expect(page.getByRole("spinbutton")).toHaveCount(0);
  expect(updates).toEqual([{ reply_reasoning_auto: true }]);
  await local.selectOption("model");
  await expect(local).toHaveValue("model");
  await local.selectOption("");
  await expect(local).toHaveValue("");
  expect(live[live.length - 1]).toMatchObject({ model_id: "first", effort: null });
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  expect(updates[1]).toEqual({ reply_reasoning_auto: false });
  await local.selectOption("off");
  await expect(local).toHaveValue("off");
  await page.keyboard.press("Escape");
  for (const id of ["second", "first"]) {
    await page.locator(".composer-model").click();
    await page.getByRole("option", { name: new RegExp(id) }).click();
    await expect(page.locator(".composer-model")).toContainText(id);
    await trigger.click();
    await expect(local).toHaveValue(id === "first" ? "off" : "");
    if (id === "second") await expect(local.locator('option[value="off"]')).toHaveCount(0);
    await page.keyboard.press("Escape");
  }
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("hello");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect.poll(() => sent).toEqual([{ model_id: "first", effort: "off" }]);
});

test("a missing contract locks the workspace until a single full check succeeds", async ({ page }) => {
  let generated = false;
  const checks: unknown[] = [];
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: { chat: [
    { id: "demo", model: "demo", enabled: true, is_default: true, supports_reasoning: true, supports_tools: true,
      reasoning_testable: true, reasoning_effort: "max", reasoning_levels: generated ? ["low", "high"] : [] },
  ] } }));
  await page.route("**/api/models/test-reasoning", (route) => {
    checks.push(route.request().postDataJSON());
    generated = true;
    return route.fulfill({ json: { ok: true, thinking: { param: "reasoning_effort", map: { low: "low", high: "high" } },
      reasoning_levels: ["low", "high"], reply_reasoning_auto: false } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByRole("button", { name: "Thinking Level", exact: true }).click();
  const level = page.getByLabel("Thinking level for this chat", { exact: true });
  const toggle = page.getByRole("switch", { name: "Adjust with Jev" });
  const generate = page.getByRole("button", { name: "Generate contract (uses quota)" });
  await expect(level).toBeDisabled();
  await expect(toggle).toBeDisabled();
  await generate.click();
  await expect(generate).toHaveCount(0);
  await expect(level).toBeEnabled();
  await expect(toggle).toBeEnabled();
  await expect(toggle).not.toBeChecked();
  await expect(level.locator('option[value="max"]')).toHaveCount(0);
  expect(checks).toEqual([{ model_id: "demo" }]);
});
