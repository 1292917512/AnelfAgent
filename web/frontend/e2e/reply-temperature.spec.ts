import { test, expect, openWebChat } from "./fixtures";

test("chat temperature survives model switches and zero is independent from inherited defaults", async ({ page }, info) => {
  const scoped: unknown[] = [];
  const saved: unknown[] = [];
  const sent: unknown[] = [];
  const base = { enabled: true, supports_tools: true, provider_id: "p", provider_name: "Demo", api_type: "openai" };
  const model = { ...base, id: "main", model: "main", is_default: true, temperature_scope: "target",
    config_revision: "v1", temperature: null, reply_temperature: 0.3, supports_reasoning: true, reasoning_levels: ["low", "high"],
    temperature_capability: { state: "adjustable", configurable: false, thinking_min: 0, exclusive_max: false } };
  const fixed = { ...base, id: "fixed", model: "fixed", temperature_capability: { state: "fixed", fixed: 1 } };
  await page.route("**/api/models/priorities", route => route.fulfill({ json: { chat: [model, fixed] } }));
  await page.route("**/api/chat/reply-preference", route => {
    scoped.push(route.request().postDataJSON());
    if (scoped.length === 2) return route.fulfill({ status: 400, json: { detail: "Could not change temperature" } });
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/models/config/model?*", route => {
    const patch = route.request().postDataJSON();
    saved.push(patch);
    Object.assign(model, patch);
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/chat/send", route => {
    sent.push(route.request().postDataJSON().reply_reasoning);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const trigger = button("Sampling temperature");
  await expect(trigger).toHaveAttribute("data-temperature", "inherit");
  await trigger.click();
  const slider = page.getByRole("slider", { name: "Temperature for this chat" });
  await expect(slider).toHaveValue("0.3");
  await slider.press("Home");
  await expect(trigger).toHaveAttribute("data-temperature", "0");
  expect(scoped).toEqual([{ chat_id: expect.any(String), model_id: "main", temperature: 0, temperature_scope: "target" }]);
  await slider.press("End");
  await expect(page.getByText("Could not change temperature").first()).toBeVisible();
  await expect(slider).toHaveValue("0");
  await button("Clear chat override").click();
  await expect(slider).toHaveValue("0.3");
  expect(scoped[2]).toMatchObject({ temperature: null });
  await page.getByRole("tab", { name: "Model defaults" }).click();
  await page.getByRole("slider", { name: "Model temperature" }).press("End");
  expect(saved).toHaveLength(0);
  await button("Save model defaults").click();
  await expect.poll(() => saved).toEqual([{ temperature: 2, expected_revision: "v1" }]);
  await page.getByRole("tab", { name: "This chat" }).click();
  await slider.press("Home");
  await expect(trigger).toHaveAttribute("data-temperature", "0");
  await page.screenshot({ path: info.outputPath("temperature.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  for (const id of ["fixed", "main"]) {
    await page.locator(".composer-model").click();
    await page.getByRole("option", { name: new RegExp(id) }).click();
    if (id === "fixed") await expect(trigger).toHaveCount(0);
  }
  await expect(trigger).toHaveAttribute("data-temperature", "0");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("hello");
  await button("Send").click();
  await expect.poll(() => sent).toEqual([{ model_id: "main", effort: "inherit", temperature: 0, temperature_scope: "target", use_model: true }]);
});

test("dragging previews locally and a thinking model enforces its minimum", async ({ page }) => {
  const changes: number[] = [];
  const model = { id: "chat", model: "chat", enabled: true, is_default: true, supports_tools: true,
    temperature_capability: { state: "adjustable", thinking_min: 0.6, exclusive_max: true } };
  await page.route("**/api/models/priorities", route => route.fulfill({ json: { chat: [model] } }));
  await page.route("**/api/chat/reply-preference", route => {
    changes.push(route.request().postDataJSON().temperature);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByRole("button", { name: "Sampling temperature" }).click();
  const slider = page.getByRole("slider", { name: "Temperature for this chat" });
  await expect(slider).toHaveAttribute("min", "0.6");
  await expect(slider).toHaveAttribute("aria-valuetext", "Model default");
  await expect(slider.locator("..")).toHaveAttribute("data-selected", "false");
  await expect(slider).toHaveAttribute("max", "1.99");
  const box = await slider.boundingBox();
  if (!box) throw new Error("Missing temperature slider");
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x, box.y + box.height / 2, { steps: 4 });
  await expect(slider).toHaveValue("0.6");
  expect(changes).toHaveLength(0);
  await page.mouse.up();
  await expect.poll(() => changes).toEqual([0.6]);
});
