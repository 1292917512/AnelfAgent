import { test, expect } from "../../../../web/frontend/e2e/fixtures";

test("WeChat QR login fits a short viewport and closes its pending session", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 320, height: 480 });
  let discarded = false;
  await page.route("**/api/adapters/", route => route.fulfill({ json: { ready: true, adapters: [
    { key: "weixin", name: "WeChat", status: "stopped", status_display: "Stopped" },
  ] } }));
  await page.route("**/api/channels/weixin/qr/start", route => route.fulfill({ json: {
    session_id: "fixture-login", qr_url: "", qr_png: "data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=",
  } }));
  await page.route("**/api/channels/weixin/qr/fixture-login/status", route => route.fulfill({ json: { status: "wait" } }));
  await page.route("**/api/channels/weixin/qr/fixture-login", route => {
    discarded = route.request().method() === "DELETE";
    return route.fulfill({ json: {} });
  });
  await page.goto("/webui/channels?channel=weixin");
  const trigger = page.getByRole("button", { name: "QR Login" });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "WeChat QR Login" });
  await expect(dialog.getByRole("img", { name: "WeChat QR Login" })).toBeVisible();
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().height <= innerHeight)).toBe(true);
  await page.keyboard.press("Escape");
  await expect.poll(() => discarded).toBe(true);
  await expect(trigger).toBeFocused();
});
