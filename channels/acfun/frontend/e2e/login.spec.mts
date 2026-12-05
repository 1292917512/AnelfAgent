import { test, expect } from "../../../../web/frontend/e2e/fixtures";

test("a narrow AcFun login keeps both methods reachable and releases late QR sessions", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 320, height: 500 });
  let requested = false;
  let discarded = false;
  let release = () => {};
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/adapters/", route => route.fulfill({ json: { ready: true, adapters: [
    { key: "acfun", name: "AcFun", status: "stopped", status_display: "Stopped" },
  ] } }));
  await page.route("**/api/channels/acfun/login/status", route => route.fulfill({ json: { logined: false } }));
  await page.route("**/api/channels/acfun/live/status", route => route.fulfill({ json: { mode: false, rooms: [], watched: [], state_events: [] } }));
  await page.route("**/api/channels/acfun/qr/start", async route => {
    requested = true;
    await pending;
    await route.fulfill({ json: { session_id: "fixture-login", qr_png: "" } });
  });
  await page.route("**/api/channels/acfun/qr/fixture-login", route => {
    discarded = route.request().method() === "DELETE";
    return route.fulfill({ json: {} });
  });
  await page.goto("/webui/channels?channel=acfun");
  const trigger = page.getByRole("button", { name: "Account Login" });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "AcFun Account Login" });
  await expect.poll(() => requested).toBe(true);
  await dialog.getByRole("tab", { name: "Password" }).click();
  release();
  await expect.poll(() => discarded).toBe(true);
  await dialog.getByLabel("Username", { exact: true }).fill("sample");
  const password = dialog.locator('input[type="password"]');
  await expect(password).toHaveAccessibleName("Password");
  await expect(password).toBeVisible();
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().height <= innerHeight)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
});
