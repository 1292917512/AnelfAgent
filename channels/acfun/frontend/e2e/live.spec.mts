import { test, expect } from "../../../../web/frontend/e2e/fixtures";

test("a live room only watches video on request and uses its own latest frame", async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 320, height: 640 });
  const source = "channel:acfun:room-1001";
  const actions: string[] = [];
  const previews: string[] = [];
  let watching = false;
  const room = {
    uid: "1001", state: "connected", title: "Sample live", user_name: "Local streamer",
    uptime: 42, watching: "12", likes: "", banana: "", danmaku_recent: 0,
    recent_danmaku: [], recent_gifts: [],
    stats: { danmaku: 0, likes: 0, gifts: 0, reconnects: 0, last_signal_age: 1 },
  };
  await page.route("**/api/adapters/", route => route.fulfill({ json: { ready: true, adapters: [
    { key: "acfun", name: "AcFun", status: "running", status_display: "Running" },
  ] } }));
  await page.route("**/api/channels/acfun/login/status", route => route.fulfill({ json: { logined: true } }));
  await page.route("**/api/channels/acfun/live/status", route => route.fulfill({ json: {
    mode: true, watched: ["1001", "1002"], channel_running: true, logined: true, state_events: [],
    rooms: [
      { ...room, media: { source, enabled: true, watching, revision: actions.length ? 12 : null,
        frame_age: actions.length ? 1 : null, listen_age: null, errors: {} } },
      { ...room, uid: "1002", media: { source: "channel:acfun:room-1002", enabled: false, errors: {} } },
    ],
  } }));
  await page.route("**/api/vision/watch", async route => {
    const body = route.request().postDataJSON();
    expect(body.source).toBe(source);
    actions.push(body.action);
    watching = body.action === "start";
    await route.fulfill({ json: { watching: watching ? [source] : [] } });
  });
  await page.route("**/api/vision/latest?**", route => {
    const url = new URL(route.request().url());
    previews.push(url.searchParams.get("source") ?? "");
    return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="36"/>' });
  });
  await page.goto("/webui/channels?channel=acfun");
  const start = page.getByRole("button", { name: "Watch video", exact: true });
  await expect(start).toBeVisible();
  await expect(page.getByText("Video source disabled")).toBeVisible();
  expect(actions).toEqual([]);
  expect(previews).toEqual([]);
  await start.click();
  const frame = page.getByRole("img", { name: "Latest live frame from streamer 1001" });
  await frame.scrollIntoViewIfNeeded();
  await expect(frame).toBeVisible();
  await expect.poll(() => previews).toEqual([source]);
  await page.getByRole("button", { name: "Stop watching video" }).click();
  await expect(start).toBeVisible();
  expect(actions).toEqual(["start", "stop"]);
  expect(await frame.evaluate(el => el.getBoundingClientRect().right <= innerWidth)).toBe(true);
  expect(previews).toEqual([source]);
});
