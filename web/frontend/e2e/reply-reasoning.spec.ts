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
  await page.getByRole("combobox", { name: "Thinking Level", exact: true }).selectOption("low");
  await page.getByRole("button", { name: "Save global model settings" }).click();
  await expect(page.getByText("Global settings saved")).toBeVisible();
  expect(updates).toEqual([{ reasoning_effort: "low" }]);
  const toggle = page.getByRole("switch", { name: "Adjust with Jev" });
  await toggle.click();
  const limit = page.getByRole("spinbutton", { name: "Automatic rounds per reply" });
  await expect(limit).toHaveValue("5");
  await limit.fill("0");
  await expect(page.getByRole("button", { name: "Save global model settings" })).toBeDisabled();
  await limit.fill("3");
  await page.getByRole("button", { name: "Save global model settings" }).click();
  await expect(page.getByText("Global settings saved")).toBeVisible();
  expect(updates[1]).toEqual({ reply_reasoning_auto: true, reply_reasoning_auto_rounds: 3 });
  await local.selectOption("model");
  await expect(local).toHaveValue("model");
  await local.selectOption("");
  await expect(local).toHaveValue("");
  expect(live[live.length - 1]).toMatchObject({ model_id: "first", effort: null });
  await toggle.click();
  await page.getByRole("button", { name: "Save global model settings" }).click();
  await expect(page.getByText("Global settings saved")).toBeVisible();
  await expect(limit).toHaveCount(0);
  expect(updates[2]).toEqual({ reply_reasoning_auto: false });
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
