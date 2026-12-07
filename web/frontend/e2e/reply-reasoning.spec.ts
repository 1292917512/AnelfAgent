import { test, expect, openWebChat } from "./fixtures";

test("chat overrides stay with their model and do not overwrite global reasoning", async ({ page }) => {
  let current = "first";
  let global = "high";
  const sent: unknown[] = [];
  const updates: unknown[] = [];
  await page.route("**/api/models/priorities", (route) => route.fulfill({ json: {
    chat: ["first", "second"].map((id) => ({ id, model: id, provider_name: "demo", is_default: current === id,
      enabled: true, supports_tools: true, supports_reasoning: true, reasoning_effort: global,
      reasoning_levels: id === "first" ? ["off", "low", "high"] : ["high"] })),
  } }));
  await page.route("**/api/models/config/default", (route) => {
    current = route.request().postDataJSON().model_id;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/models/config/model?*", (route) => {
    const body = route.request().postDataJSON();
    updates.push(body);
    global = body.reasoning_effort;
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
  expect(updates).toEqual([]);
  await page.getByRole("combobox", { name: "Thinking Level", exact: true }).selectOption("low");
  await page.getByRole("button", { name: "Save global model settings" }).click();
  await expect(page.getByText("Global settings saved")).toBeVisible();
  expect(updates).toEqual([{ reasoning_effort: "low" }]);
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
