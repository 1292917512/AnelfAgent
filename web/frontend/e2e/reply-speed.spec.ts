import { test, expect, installEventStream, openWebChat } from "./fixtures";

test("reply speed is scoped, preserves thinking and reports failed updates", async ({ page }, info) => {
  const scoped: unknown[] = [];
  const saved: unknown[] = [];
  const sent: unknown[] = [];
  let fail = false;
  const plan = { id: "plan/main", model: "gpt-6.3-astra", provider_name: "ChatGPT", provider_id: "plan",
    api_type: "chatgpt_plan", supports_reasoning: true, enabled: true, supports_tools: true, is_default: true,
    reasoning_levels: ["low", "high"], reasoning_effort: "high", reply_speed: "standard", speed_levels: ["fast"] };
  const ordinary = { id: "ordinary", model: "ordinary", provider_id: "plain", enabled: true, supports_tools: true };
  const other = { ...ordinary, id: "other", model: "other", provider_name: "Gateway", speed_levels: ["fast", "ultrafast"] };
  await page.route("**/api/models/priorities", route => route.fulfill({ json: { chat: [plan, ordinary, other] } }));
  await page.route("**/api/models/config/model?*", route => {
    const patch = route.request().postDataJSON();
    saved.push(patch);
    Object.assign(plan, patch);
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/chat/reply-preference", route => {
    expect(route.request().method()).toBe("PATCH");
    const data = route.request().postDataJSON();
    if (fail) return route.fulfill({ status: 400, json: { detail: "Cannot switch right now" } });
    scoped.push(data);
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/chat/reply-reasoning", route => route.fulfill({ json: { ok: true } }));
  await page.route("**/api/chat/send", route => {
    sent.push(route.request().postDataJSON().reply_reasoning);
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const speed = button("Reply speed");
  await expect(speed).toHaveAttribute("data-speed", "standard");
  await speed.click();
  await expect(button("Ultrafast")).toHaveCount(0);
  await expect(page.getByText(/Faster replies can use more/)).toBeVisible();
  await button("Fast").click();
  await expect(speed).toHaveAttribute("data-speed", "fast");
  expect(saved).toEqual([]);
  expect(scoped).toEqual([{ chat_id: expect.any(String), model_id: "plan/main", speed: "fast" }]);
  await page.screenshot({ path: info.outputPath("session-speed.png") });
  fail = true;
  await button("Standard").click();
  await expect(page.getByText("Cannot switch right now").first()).toBeVisible();
  await expect(speed).toHaveAttribute("data-speed", "fast");
  fail = false;
  await button("Use model default").click();
  await expect(speed).toHaveAttribute("data-speed", "standard");
  await page.getByRole("tab", { name: "Model defaults" }).click();
  await button("Fast").click();
  await page.getByRole("switch", { name: /Retry at Standard/ }).click();
  expect(saved).toEqual([]);
  await button("Save model defaults").click();
  await expect(speed).toHaveAttribute("data-speed", "fast");
  expect(saved).toEqual([{ reply_speed: "fast", speed_fallback: true }]);
  await page.screenshot({ path: info.outputPath("global-speed.png") });
  await page.getByRole("tab", { name: "This chat" }).click();
  await button("Standard").click();
  await expect(speed).toHaveAttribute("data-speed", "standard");
  await page.keyboard.press("Escape");
  await button("Thinking Level").click();
  await page.getByRole("switch", { name: "Use model default" }).click();
  const slider = page.getByRole("slider", { name: "Thinking level for this chat" });
  await slider.press("Home");
  await expect(slider).toHaveAttribute("aria-valuetext", "Low");
  await page.keyboard.press("Escape");
  for (const id of ["ordinary", "other", "plan/main"]) {
    await page.locator(".composer-model").click();
    await page.getByRole("option", { name: new RegExp(id) }).click();
    if (id === "ordinary") await expect(speed).toHaveCount(0);
    if (id === "other") {
      await speed.click();
      await button("Ultrafast").click();
      await expect(speed).toHaveAttribute("data-speed", "ultrafast");
      await page.keyboard.press("Escape");
    }
  }
  await expect(speed).toHaveAttribute("data-speed", "standard");
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("hello");
  await button("Send").click();
  await expect.poll(() => sent).toEqual([{ model_id: "plan/main", effort: "low", speed: "standard", use_model: true }]);
  expect(plan.reply_speed).toBe("fast");
});


test("an agent or another device changes availability without reloading this chat", async ({ page }) => {
  await installEventStream(page);
  let state = "paused";
  let levels = ["fast"];
  let connection = "a";
  let reads = 0;
  await page.route("**/api/chat/reply-preference", route => {
    expect(route.request().postDataJSON().speed_scope).toBe("a");
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/models/priorities", route => {
    reads += 1;
    return route.fulfill({ json: { chat: [{ id: "m", model: "remote", provider_name: "Account",
      provider_id: "plan", api_type: "chatgpt_plan", is_default: true, supports_tools: true,
      availability: state, enabled: true, speed_levels: levels, speed_scope: connection }] } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const speed = page.getByRole("button", { name: "Reply speed", exact: true });
  const draft = page.getByRole("textbox", { name: "Message", exact: true });
  await draft.fill("Draft to keep");
  const changed = async () => {
    const previous = reads;
    await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", {
      detail: { event: "models_changed", data: {} },
    })));
    await expect.poll(() => reads).toBeGreaterThan(previous);
  };
  await expect(speed).toHaveCount(0);
  state = "ready";
  await changed();
  await expect(speed).toBeVisible();
  await speed.click();
  await page.getByRole("button", { name: "Fast", exact: true }).click();
  await expect(speed).toHaveAttribute("data-speed", "fast");
  connection = "b";
  await changed();
  await expect(speed).toHaveAttribute("data-speed", "standard");
  await speed.click();
  state = "signed_out";
  await changed();
  await expect(speed).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Fast", exact: true })).toHaveCount(0);
  state = "ready";
  levels = [];
  await changed();
  await expect(speed).toHaveCount(0);
  await expect(draft).toHaveValue("Draft to keep");
});

test("model defaults retain the draft on an agent edit and reject stale writes", async ({ page }) => {
  await installEventStream(page);
  const saved: unknown[] = [];
  const model = { id: "plan/main", model: "gpt-6.3-astra", api_type: "chatgpt_plan",
    provider_name: "Account", provider_id: "plan", enabled: true, is_default: true,
    availability: "ready", supports_tools: true, speed_levels: ["fast"], config_revision: "v1" };
  await page.route("**/api/models/priorities", route => route.fulfill({ json: { chat: [model] } }));
  await page.route("**/api/models/config/model?*", route => {
    const data = route.request().postDataJSON();
    saved.push(data);
    if (data.expected_revision !== model.config_revision) {
      return route.fulfill({ status: 409, json: { detail: "Revision conflict" } });
    }
    Object.assign(model, { reply_speed: data.reply_speed, config_revision: "v4" });
    return route.fulfill({ json: { status: "ok", config_revision: "v4" } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const speed = button("Reply speed");
  const save = button("Save model defaults");
  const warning = page.getByText(/Model settings changed elsewhere/);
  const edit = async () => {
    await speed.click();
    await page.getByRole("tab", { name: "Model defaults" }).click();
    await button("Fast").click();
    await expect(save).toBeEnabled();
  };
  await edit();
  model.config_revision = "v2";
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", {
    detail: { event: "models_changed", data: {} },
  })));
  await expect(warning).toBeVisible();
  await expect(button("Fast")).toHaveAttribute("aria-pressed", "true");
  await expect(save).toBeDisabled();
  expect(saved).toEqual([]);
  await page.keyboard.press("Escape");
  await edit();
  model.config_revision = "v3";
  await save.click();
  await expect(warning).toBeVisible();
  await expect(save).toBeDisabled();
  await page.keyboard.press("Escape");
  await edit();
  await save.click();
  await expect(speed).toHaveAttribute("data-speed", "fast");
  await expect(warning).toHaveCount(0);
  expect(saved).toEqual([
    { reply_speed: "fast", expected_revision: "v2" },
    { reply_speed: "fast", expected_revision: "v3" },
  ]);
});
