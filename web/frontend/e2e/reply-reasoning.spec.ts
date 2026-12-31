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
  const local = page.getByRole("slider", { name: "Thinking level for this chat", exact: true });
  const inherit = page.getByRole("switch", { name: "Use model default" });
  await trigger.click();
  await expect(inherit).toBeChecked();
  await expect(local).toHaveCount(0);
  await inherit.click();
  await expect(local).toHaveAttribute("aria-valuetext", "High");
  expect(live).toEqual([]);
  await local.press("Home");
  await expect(local).toHaveAttribute("aria-valuetext", "Off");
  await expect(local).toBeEnabled();
  expect(live).toEqual([{ chat_id: expect.any(String), model_id: "first", effort: "off" }]);
  expect(updates).toEqual([]);
  await expect(page.getByRole("combobox", { name: "Thinking Level", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /Generate contract/ })).toHaveCount(0);
  const toggle = page.getByRole("switch", { name: "Adjust with the judgment model" });
  await toggle.click();
  await expect(toggle).toBeChecked();
  await expect(page.getByRole("spinbutton")).toHaveCount(0);
  expect(updates).toEqual([]);
  await expect(local).toHaveCount(0);
  await expect(inherit).toHaveCount(0);
  await expect(toggle).toBeEnabled();
  expect(live[live.length - 1]).toMatchObject({ model_id: "first", effort: "session_auto" });
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  await expect(inherit).toBeChecked();
  await expect(local).toHaveCount(0);
  expect(live[live.length - 1]).toMatchObject({ model_id: "first", effort: null });
  expect(updates).toEqual([]);
  await page.getByRole("tab", { name: "Model defaults", exact: true }).click();
  await toggle.click();
  expect(updates).toEqual([]);
  await page.getByRole("button", { name: "Save model defaults", exact: true }).click();
  await expect.poll(() => updates).toEqual([{ reply_reasoning_auto: true }]);
  await expect(toggle).toBeEnabled();
  await toggle.click();
  await page.getByRole("button", { name: "Save model defaults", exact: true }).click();
  await expect.poll(() => updates[1]).toEqual({ reply_reasoning_auto: false });
  await page.getByRole("tab", { name: "This chat", exact: true }).click();
  await inherit.click();
  await local.press("Home");
  await expect(local).toHaveAttribute("aria-valuetext", "Off");
  await expect(local).toBeEnabled();
  await page.keyboard.press("Escape");
  for (const id of ["second", "first"]) {
    await page.locator(".composer-model").click();
    await page.getByRole("option", { name: new RegExp(id) }).click();
    await expect(page.locator(".composer-model")).toContainText(id);
    expect(current).toBe("first");
    await trigger.click();
    if (id === "second") {
      await expect(inherit).toBeChecked();
      await inherit.click();
      await expect(local).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Use High", exact: true })).toBeVisible();
    } else {
      await expect(local).toHaveValue("0");
      await expect(local).toHaveAttribute("max", "2");
    }
    await page.keyboard.press("Escape");
  }
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("hello");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect.poll(() => sent).toEqual([{ model_id: "first", effort: "off", use_model: true }]);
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
  const level = page.getByRole("slider", { name: "Thinking level for this chat", exact: true });
  const toggle = page.getByRole("switch", { name: "Adjust with the judgment model" });
  const generate = page.getByRole("button", { name: "Generate contract (uses quota)" });
  const follow = page.getByRole("switch", { name: "Use model default" });
  await expect(follow).toBeChecked();
  await expect(follow).toBeDisabled();
  await expect(level).toHaveCount(0);
  await expect(toggle).toBeDisabled();
  await generate.click();
  await expect(generate).toHaveCount(0);
  await expect(level).toHaveCount(0);
  await expect(follow).toBeChecked();
  await follow.click();
  await expect(level).toBeEnabled();
  await expect(toggle).toBeEnabled();
  await expect(toggle).not.toBeChecked();
  await expect(level).toHaveAttribute("max", "1");
  expect(checks).toEqual([{ model_id: "demo" }]);
});

test("a reasoning drag previews verified levels and submits only the release position", async ({ page }, info) => {
  const sent: unknown[] = [];
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: { chat: [{
    id: "Reasoning model", model: "demo", enabled: true, is_default: true, supports_reasoning: true,
    reasoning_effort: "high", reasoning_levels: ["minimal", "low", "medium", "high", "xhigh", "max"],
  }] } }));
  await page.route("**/api/chat/reply-reasoning", (route) => {
    sent.push(route.request().postDataJSON().effort);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByRole("button", { name: "Thinking Level", exact: true }).click();
  await page.getByRole("switch", { name: "Use model default" }).click();
  const slider = page.getByRole("slider", { name: "Thinking level for this chat" });
  const box = (await slider.boundingBox())!;
  const y = box.y + box.height / 2;
  await expect(slider).toHaveValue("3");
  await expect(slider).toHaveAttribute("max", "5");
  await page.mouse.move(box.x + 10, y);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * .42, y, { steps: 5 });
  await expect(slider).toHaveAttribute("aria-valuetext", "Medium");
  expect(sent).toEqual([]);
  await page.mouse.move(box.x + box.width - 4, y, { steps: 6 });
  await page.mouse.up();
  await expect(slider).toHaveAttribute("aria-valuetext", "Max");
  await expect(slider).toBeEnabled();
  expect(sent).toEqual(["max"]);
  await slider.press("ArrowLeft");
  await expect(slider).toHaveAttribute("aria-valuetext", "Extra High");
  await expect(slider).toBeEnabled();
  expect(sent).toEqual(["max", "xhigh"]);
  await page.getByRole("dialog", { name: "Thinking Level" }).screenshot({ path: info.outputPath("effort-slider.png") });
  if (info.project.name === "mobile") {
    await page.touchscreen.tap(box.x + 4, y);
    await expect(slider).toHaveAttribute("aria-valuetext", "Minimal");
    await expect(slider).toBeEnabled();
    expect(sent).toEqual(["max", "xhigh", "minimal"]);
  }
});

test("a switch-only contract never displays a graduated scale or invents an effort", async ({ page }) => {
  const sent: unknown[] = [];
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: { chat: [{
    id: "Binary", model: "binary", enabled: true, is_default: true, supports_reasoning: true,
    reasoning_levels: ["off", "high"], reasoning_switch_only: true,
  }] } }));
  await page.route("**/api/chat/reply-reasoning", (route) => {
    sent.push(route.request().postDataJSON().effort);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByRole("button", { name: "Thinking Level", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Thinking Level" });
  await expect(dialog.getByRole("slider")).toHaveCount(0);
  await dialog.getByRole("switch", { name: "Use model default" }).click();
  const thinking = dialog.getByRole("switch", { name: "Thinking level for this chat" });
  await expect(thinking).toBeChecked();
  await thinking.click();
  await expect(thinking).not.toBeChecked();
  await expect(thinking).toBeEnabled();
  await thinking.click();
  await expect(thinking).toBeChecked();
  await expect(thinking).toBeEnabled();
  expect(sent).toEqual(["off", "high"]);
  await dialog.getByRole("switch", { name: "Use model default" }).click();
  await expect(thinking).toHaveCount(0);
  expect(sent).toEqual(["off", "high", null]);
});
