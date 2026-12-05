import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "./fixtures";

test("channel APIs fit a narrow drawer and return focus to the channel directory", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 320, height: 568 });
  const tool = "read_channel_metadata_and_permissions_for_the_selected_workspace";
  await page.route("**/api/adapters/telegram/tools", route => route.fulfill({ json: {
    ready: true, running: true, tools: [{ name: tool, description: "", common: true, sensitive: false, enabled: true, globally_enabled: true,
      params: [{ name: "include_history", type: "boolean", required: false, description: "" }] }],
  } }));
  await page.goto("/webui/channels");
  const trigger = page.getByRole("button", { name: "APIs", exact: true });
  await trigger.click();
  const drawer = page.getByRole("dialog", { name: "Telegram APIs" });
  await expect(drawer.getByRole("switch", { name: "Enable " + tool + " on this channel" })).toBeChecked();
  await drawer.getByRole("button", { name: "Test", exact: true }).click();
  await drawer.getByRole("combobox", { name: "include_history" }).selectOption("true");
  expect(await drawer.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().width <= innerWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
});

test("stopping a channel refreshes its startup switch without changing context injection", async ({ page }) => {
  let enabled = true;
  await page.route("**/api/adapters/", (route) => route.fulfill({ json: { ready: true, adapters: [{
    key: "http_api", name: "HTTP/HTTPS API", status: enabled ? "running" : "stopped",
    status_display: enabled ? "Running" : "Stopped",
  }] } }));
  await page.route("**/api/config/meta", (route) => route.fulfill({ json: { groups: [{
    group: "adapter/http_api", items: [
      { key: "http_api_enabled", description: "Start channel", type: "boolean", value: enabled, default: true, editable: true },
      { key: "http_api_context_inject", description: "Inject context", type: "boolean", value: true, default: true, editable: true },
    ],
  }] } }));
  await page.route("**/api/adapters/http_api/toggle", (route) => {
    enabled = false;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.goto("/webui/channels");
  const search = page.getByRole("searchbox", { name: "Search channels" });
  await search.fill("http");
  await page.getByRole("button", { name: /HTTP\/HTTPS API.*Running/ }).click();
  await expect(page).toHaveURL(/channel=http_api/);
  const startup = page.getByRole("switch", { name: "Start channel" });
  await expect(startup).toBeChecked();
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(startup).not.toBeChecked();
  await expect(page.getByRole("switch", { name: "Inject context" })).toBeChecked();
  await page.getByRole("button", { name: "Back to channels" }).click();
  await expect(search).toHaveValue("http");
  await expect(page.getByRole("button", { name: /HTTP\/HTTPS API.*Stopped/ })).toBeFocused();
});

test("channel reload preserves filters and drafts, serializes actions and reports partial failures", async ({ page, isMobile }, info) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 800 });
  let calls = 0;
  let allCalls = 0;
  let version = 1;
  let release = () => {};
  const summary = { added: [], removed: [], reloaded: ["telegram"], failed: [], total: 2 };
  await page.route("**/api/adapters/", (route) => route.fulfill({ json: { ready: true, adapters: [
    { key: "telegram", name: "Telegram", status: "reconnecting", status_display: "Reconnecting", detail: `Connected ${version}`, capabilities: [] },
    { key: "matrix", name: "Matrix", status: "stopped", status_display: "Stopped", capabilities: [] },
  ] } }));
  await page.route("**/api/adapters/telegram/reload", async (route) => {
    calls += 1;
    if (calls === 1) {
      await route.fulfill({ status: 500, json: { detail: "Reload failed; previous channel restored" } });
      return;
    }
    await new Promise<void>((resolve) => { release = resolve; });
    version += 1;
    await route.fulfill({ json: summary });
  });
  await page.route("**/api/adapters/reload", (route) => {
    allCalls += 1;
    return route.fulfill({ json: { ...summary, reloaded: [], failed: ["matrix"] } });
  });
  await page.goto("/webui/channels?channel=telegram");
  const reload = page.getByRole("button", { name: "Reload channel Telegram", exact: true });
  await expect(reload).toBeVisible();
  const field = page.getByLabel("Bot token", { exact: true });
  await field.fill("unsaved-token");
  await expect(reload).toBeDisabled();
  await expect(page.getByRole("button", { name: "Sync all channels", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "Reset", exact: true }).click();
  await reload.click();
  await expect(page.getByRole("alert")).toContainText("previous channel restored");
  await expect(page.getByText("Connected 1", { exact: true })).toBeVisible();
  await reload.click();
  await expect(reload).toHaveAttribute("aria-busy", "true");
  await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Sync all channels", exact: true })).toBeDisabled();
  release();
  await expect(page.getByText("Connected 2", { exact: true })).toBeVisible();
  await expect(reload).toBeEnabled();
  await expect(page).toHaveURL(/channel=telegram/);
  await expect(page.getByRole("heading", { name: "Telegram", exact: true })).toBeVisible();
  await expect(field).toHaveValue("abcd****5678");
  expect(allCalls).toBe(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  await page.screenshot({ path: info.outputPath("single-channel-reload.png"), animations: "disabled" });
  await page.getByRole("button", { name: "Sync all channels", exact: true }).click();
  await expect(page.getByText("Some channels failed to reload: matrix. Check channel status and server logs.", { exact: true })).toBeVisible();
  expect(calls).toBe(2);
});
