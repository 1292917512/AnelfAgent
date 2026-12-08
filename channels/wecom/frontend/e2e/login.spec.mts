import type { Page } from "@playwright/test";
import { test, expect } from "../../../../web/frontend/e2e/fixtures";

async function setupPage(page: Page, savedId = "", savedName = "") {
  await page.route("**/api/adapters/", route => route.fulfill({ json: { ready: true, adapters: [
    { key: "wecom", name: "WeCom personal account", status: "stopped", status_display: "Stopped" },
    { key: "wecombot", name: "WeCom smart bot", status: "stopped", status_display: "Stopped" },
  ] } }));
  await page.route("**/api/config/meta", route => route.fulfill({ json: { groups: [{ group: "adapter/wecom", items: [
    { key: "wecom_my_name", tag: "name", description: "Name", type: "string", value: savedName, editable: true },
    { key: "wecom_my_userid", tag: "identity", description: "ID", type: "string", value: savedId, editable: true },
    { key: "wecom_dm_userids", tag: "peers", description: "Colleagues", type: "string", value: "", editable: true },
    { key: "wecom_allow_groups", tag: "groups", description: "Groups", type: "boolean", value: true, editable: true },
  ] }] } }));
}

test("WeCom employee QR authorization stays separate from the optional bot", async ({ page }) => {
  await setupPage(page);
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
  let lookups = 0;
  await page.route("**/api/channels/wecom/identity", route => {
    lookups++;
    return route.fulfill({ json: { name: "Evan", userid: "staff-8" } });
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
  expect(lookups).toBe(0);
  await page.getByRole("button", { name: "Authorize via QR" }).click();
  const dialog = page.getByRole("dialog", { name: "Authorize your WeCom account" });
  await expect(dialog.getByRole("img", { name: "Authorize your WeCom account" })).toBeVisible();
  await expect(dialog.getByText(/Authorization saved/)).toBeVisible();
  await expect.poll(() => closed).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("textbox", { name: /My WeCom display name/ })).toHaveValue("Evan");
  await expect(page.getByRole("textbox", { name: "Authorized member ID" })).toHaveValue("staff-8");
  expect(lookups).toBe(1);
  await page.getByRole("textbox", { name: /Your name/ }).fill("Alice");
  await page.getByRole("button", { name: "Find members" }).click();
  await page.getByRole("button", { name: "Monitor direct messages" }).click();
  await expect(page.getByRole("textbox", { name: /Colleagues to monitor/ })).toHaveValue("staff-1");
  await page.route("**/api/channels/wecom/check", route => {
    expect(route.request().postDataJSON()).toEqual({ name: "Evan", userid: "staff-8", peers: "staff-1", groups: true });
    return route.fulfill({ status: 409, json: { detail: "853006" } });
  });
  await page.getByRole("button", { name: "Check access" }).click();
  await expect(page.getByText("853006", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save and connect" })).toBeDisabled();
});

async function authorized(page: Page) {
  await page.route("**/api/channels/wecom/setup", route => route.fulfill({ json: {
    installed: true, authorized: true, version: "1.3.4", ready: true, supported: true, status: "stopped",
  } }));
}

test("WeCom fills missing details for an existing authorization without replacing an edited name", async ({ page }) => {
  await setupPage(page);
  await authorized(page);
  let release!: () => void;
  const ready = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/channels/wecom/identity", async route => {
    await ready;
    await route.fulfill({ json: { name: "Evan", userid: "staff-8" } });
  });
  await page.goto("/webui/channels?channel=wecom");
  const name = page.getByRole("textbox", { name: /My WeCom display name/ });
  await name.fill("My nickname");
  release();
  await expect(page.getByRole("textbox", { name: "Authorized member ID" })).toHaveValue("staff-8");
  await expect(name).toHaveValue("My nickname");
  await name.clear();
  await expect(name).toHaveValue("");
  await expect(page.getByRole("button", { name: "Save settings" })).toBeEnabled();
});

test("WeCom requires an explicit choice when the authorized employee changes", async ({ page }) => {
  await setupPage(page, "staff-old", "Previous");
  await authorized(page);
  await page.route("**/api/channels/wecom/identity", route => route.fulfill({ json: { name: "Evan", userid: "staff-8" } }));
  await page.goto("/webui/channels?channel=wecom");
  const useAccount = page.getByRole("button", { name: "Use authorized account" });
  await expect(useAccount).toBeVisible();
  const id = page.getByRole("textbox", { name: "Authorized member ID" });
  await expect(id).toHaveValue("staff-old");
  await expect(page.getByRole("button", { name: "Save and connect" })).toBeDisabled();
  await useAccount.click();
  await expect(id).toHaveValue("staff-8");
  await expect(page.getByRole("textbox", { name: /My WeCom display name/ })).toHaveValue("Evan");
  await expect(page.getByRole("button", { name: "Save and connect" })).toBeEnabled();
});

test("WeCom keeps manual selection available if identity cannot be resolved", async ({ page }) => {
  await setupPage(page);
  await authorized(page);
  await page.route("**/api/channels/wecom/identity", route => route.fulfill({ status: 409, json: { detail: "ambiguous" } }));
  await page.route("**/api/channels/wecom/contacts", route => route.fulfill({ json: [{ name: "Evan", userid: "staff-8" }] }));
  await page.goto("/webui/channels?channel=wecom");
  await expect(page.getByText(/couldn't identify you/)).toBeVisible();
  await page.getByRole("textbox", { name: /Your name/ }).fill("Evan");
  await page.getByRole("button", { name: "Find members" }).click();
  await page.getByRole("button", { name: "This is me" }).click();
  await expect(page.getByRole("textbox", { name: "Authorized member ID" })).toHaveValue("staff-8");
  await expect(page.getByRole("textbox", { name: /My WeCom display name/ })).toHaveValue("Evan");
  await expect(page.getByText(/couldn't identify you/)).toHaveCount(0);
});

test("WeCom lets a member with only a detected ID fill the name from a matching contact", async ({ page }) => {
  await setupPage(page);
  await authorized(page);
  await page.route("**/api/channels/wecom/identity", route => route.fulfill({ json: { name: "", userid: "staff-8" } }));
  await page.route("**/api/channels/wecom/contacts", route => route.fulfill({ json: [{ name: "Evan", userid: "staff-8" }] }));
  let saved: unknown;
  await page.route("**/api/config/meta/channels/wecom", route => {
    saved = route.request().postDataJSON();
    return route.fulfill({ json: { values: saved } });
  });
  await page.goto("/webui/channels?channel=wecom");
  await expect(page.getByRole("textbox", { name: "Authorized member ID" })).toHaveValue("staff-8");
  await page.getByRole("textbox", { name: /Your name/ }).fill("Evan");
  await page.getByRole("button", { name: "Find members" }).click();
  await page.getByRole("button", { name: "This is me" }).click();
  await expect(page.getByRole("textbox", { name: /My WeCom display name/ })).toHaveValue("Evan");
  expect(saved).toBeUndefined();
  await page.getByRole("button", { name: "Save settings" }).click();
  await expect.poll(() => saved).toEqual({ wecom_my_userid: "staff-8", wecom_my_name: "Evan" });
});
