import { test, expect } from "./fixtures";

test("account provider stays optional through sign-in, catalog selection and activation", async ({ page }) => {
  const spec = { title: "ChatGPT", protocol: "responses", features: ["summary", "verbosity", "web_search"],
    builtin_tools: ["web_search", "file_search"],
    usage_scope: "registration", disconnect_help_url: "https://help.openai.com/en/articles/20001542",
    usage_url: "https://chatgpt.com/settings/usage" };
  const slug = "demo-model";
  const name = "personal/" + slug;
  const account = { signed_in: false, account: "", pending: false, authorized: false, error: "", paused: false, until: 0 };
  const provider = { id: "personal", api_type: "chatgpt_plan", name: "ChatGPT", account: spec, account_enabled: false,
    api_key: "", base_url: "https://api.openai.com/v1", proxy_mode: "system", media_protocol: "", model_count: 0 };
  const model = { id: name, model: slug, model_types: ["chat"], enabled: false, supports_tools: true,
    supports_vision: true, supports_reasoning: true, reasoning_levels: ["high"], chat_protocol: "responses",
    speed_levels: ["fast"], reply_speed: "standard", speed_fallback: false,
    context_window: 20000, extra_body: {}, request_params: {}, extra_headers: {},
    builtin_tools: [{ type: "file_search", options: { query: "web_search, test" } }], timeout: 120 };
  const errors: string[] = [];
  page.on("pageerror", e => errors.push(e.message));
  const changes: string[] = [];
  let created = false;
  await page.route("**/api/models/**", async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname.replace("/api/models/", "");
    if (req.method() === "GET") {
      const data: Record<string, unknown> = {
        "api-types": { api_types: [{ value: "openai", group: "common" },
          { value: provider.api_type, group: "other", default_base_url: provider.base_url, account: spec }] },
        "media-protocols": { protocols: [] }, "model-types": { types: ["chat", "vision"] },
        providers: created ? [provider] : [],
        priorities: { chat: [{ id: "ordinary", provider_id: "base", enabled: true, supports_tools: true, is_default: true }] },
        "providers/personal/account": account,
        "providers/personal/models": provider.model_count ? [model] : [],
        "providers/personal/remote-models": { models: [{ id: slug, display_name: "Demo Model",
          settings: { model: slug, chat_protocol: "responses", supports_vision: true, model_types: ["chat"] } }] },
      };
      await route.fulfill({ json: data[path] ?? {} });
      return;
    }
    changes.push(path);
    const body = req.postDataJSON();
    if (path === "providers") {
      expect(body).toMatchObject({ id: "personal", api_type: "chatgpt_plan", api_key: "", base_url: provider.base_url });
      created = true;
    }
    if (path === "providers/personal/account/login") {
      Object.assign(account, { authorized: true, signed_in: true, account: "user@example.invalid" });
    }
    if (path === "providers/personal/models") {
      expect(body).toMatchObject({ id: name, model: slug, supports_vision: true, chat_protocol: "responses" });
      provider.model_count = 1;
    }
    if (path === "providers/personal/account/enable") provider.account_enabled = true;
    if (path === "providers/personal/account/disable") provider.account_enabled = false;
    if (path === "providers/personal/account/logout") {
      Object.assign(account, { authorized: false, signed_in: false, account: "" });
      provider.account_enabled = false;
    }
    if (path === "config/model") Object.assign(model, body);
    await route.fulfill({ json: path.includes("/account/") ? account : { status: "ok" } });
  });

  await page.goto("/webui/models");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  await button("Add Provider").click();
  const dialog = page.getByRole("dialog", { name: "New Provider" });
  await dialog.getByLabel("Provider ID").fill("personal");
  await dialog.getByLabel("API Key").fill("must-be-cleared");
  await dialog.getByLabel("API Type").selectOption("chatgpt_plan");
  await expect(dialog.getByLabel("API Key")).toHaveCount(0);
  await button("Create").click();
  const toggle = page.getByRole("switch", { name: "Enable provider", exact: true });
  await expect(toggle).toBeDisabled();
  await expect(button("Browse Remote Models")).toBeDisabled();
  await button("Continue with ChatGPT").click();
  await button("Got it").click();
  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await button("Browse Remote Models").click();
  await page.getByText("Demo Model", { exact: true }).click();
  await button("Add Selected Models").click();
  const modelSwitch = page.getByRole("switch", { name: "Enable " + name });
  await expect(modelSwitch).toHaveAttribute("aria-checked", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-checked", "true");
  await modelSwitch.click();
  await expect(modelSwitch).toHaveAttribute("aria-checked", "true");
  await page.getByText(name, { exact: true }).first().click();
  await expect(button("Set as global chat model")).toBeVisible();
  await button("Edit").last().click();
  const editor = page.getByRole("dialog", { name: /Edit Model Config/ });
  await expect(editor.getByRole("button", { name: "Ultrafast", exact: true })).toHaveCount(0);
  await editor.getByRole("button", { name: "Fast", exact: true }).click();
  await editor.getByRole("switch", { name: /Retry at Standard/ }).click();
  await editor.getByRole("switch", { name: "Show model-provided reasoning summaries" }).click();
  const web = editor.getByRole("switch", { name: "Allow provider web search" });
  const file = editor.getByRole("switch", { name: "file_search" });
  await expect(web).toHaveAttribute("aria-checked", "false");
  await expect(file).toHaveAttribute("aria-checked", "true");
  await file.click();
  await file.click();
  await web.click();
  await expect(file).toHaveAttribute("aria-checked", "true");
  await editor.getByLabel("Response length").selectOption("low");
  await editor.getByRole("button", { name: "Save", exact: true }).click();
  await expect(editor).toHaveCount(0);
  expect(model.extra_body).toEqual({ summary: "auto", verbosity: "low" });
  expect(model.builtin_tools).toEqual([{ type: "file_search", options: { query: "web_search, test" } }, "web_search"]);
  expect(model).toMatchObject({ reply_speed: "fast", speed_fallback: true });
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await expect(button("Set as global chat model")).toHaveCount(0);
  await expect(modelSwitch).toHaveAttribute("aria-checked", "true");
  await page.getByText("Devices, limits and sign-out").click();
  await expect(page.getByText(/every device sharing the connection/)).toBeVisible();
  await expect(page.getByRole("link", { name: "How to disconnect this app in ChatGPT" }))
    .toHaveAttribute("href", spec.disconnect_help_url);
  await button("Sign out").click();
  await expect(button("Continue with ChatGPT")).toBeVisible();
  await expect(page.getByText("user@example.invalid")).toHaveCount(0);
  await expect(toggle).toBeDisabled();
  await expect(button("Browse Remote Models")).toBeDisabled();
  expect(changes).toEqual(["providers", "providers/personal/account/login", "providers/personal/models",
    "providers/personal/account/enable", "config/model", "config/model", "providers/personal/account/disable",
    "providers/personal/account/logout"]);
  expect(errors).toEqual([]);
});
