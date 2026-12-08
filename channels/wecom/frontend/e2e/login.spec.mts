import { test, expect } from "../../../../web/frontend/e2e/fixtures";

test("WeCom employee QR authorization stays separate from the optional bot", async ({ page }) => {
  await page.route("**/api/adapters/", route => route.fulfill({ json: { ready: true, adapters: [
    { key: "wecom", name: "WeCom personal account", status: "stopped", status_display: "Stopped" },
    { key: "wecombot", name: "WeCom smart bot", status: "stopped", status_display: "Stopped" },
  ] } }));
  await page.route("**/api/config/meta", route => route.fulfill({ json: { groups: [{ group: "adapter/wecom", items: [
    { key: "wecom_dm_userids", tag: "peers", description: "Colleagues", type: "string", value: "", editable: true },
    { key: "wecom_allow_groups", tag: "groups", description: "Groups", type: "boolean", value: true, editable: true },
  ] }] } }));
  let installed = false;
  let authorized = false;
  await page.route("**/api/channels/wecom/setup", route => route.fulfill({ json: {
    installed, authorized, version: installed ? "1.3.4" : "", ready: installed, supported: true,
    source: "channel", status: "stopped", recommended: "1.3.4",
  } }));
  await page.route("**/api/channels/wecom/install", route => {
    installed = true;
    return route.fulfill({ json: {} });
  });
  let closed = false;
  await page.route("**/api/channels/wecom/qr/start", route => route.fulfill({ json: {
    session_id: "offline", qr_png: "data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=",
  } }));
  await page.route("**/api/channels/wecom/qr/offline/status", route => { authorized = true; return route.fulfill({ json: { status: "confirmed" } }); });
  await page.route("**/api/channels/wecom/qr/offline", route => {
    closed = route.request().method() === "DELETE";
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/channels/wecom/contacts", route => route.fulfill({ json: [{ name: "Alice", userid: "staff-1" }] }));
  await page.goto("/webui/channels?channel=wecom");
  await expect(page.getByRole("button", { name: "Authorize via QR" })).toBeDisabled();
  await page.getByRole("button", { name: /Install official CLI/ }).click();
  await page.getByRole("button", { name: "Authorize via QR" }).click();
  const dialog = page.getByRole("dialog", { name: "Authorize your WeCom account" });
  await expect(dialog.getByRole("img", { name: "Authorize your WeCom account" })).toBeVisible();
  await expect(dialog.getByText(/Authorization saved/)).toBeVisible();
  await expect.poll(() => closed).toBe(true);
  await page.keyboard.press("Escape");
  await page.getByRole("textbox", { name: /Your name/ }).fill("Alice");
  await page.getByRole("button", { name: "Find members" }).click();
  await page.getByRole("button", { name: "Monitor direct messages" }).click();
  await expect(page.getByRole("textbox", { name: /Colleagues to monitor/ })).toHaveValue("staff-1");
  await page.route("**/api/channels/wecom/check", route =>
    route.fulfill({ status: 409, json: { detail: "853006" } }));
  await page.getByRole("button", { name: "Check access" }).click();
  await expect(page.getByText("853006", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save and connect" })).toBeDisabled();
});
