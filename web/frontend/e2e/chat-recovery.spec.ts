import { test, expect, openWebChat, closeWebChatOverlay, installEventStream } from "./fixtures";
import type { ActivityRun } from "../src/lib/types/activity";

test("a delivered image stays visible after history catch-up and a full page reload", async ({ page }) => {
  await installEventStream(page);
  const media = { cid: "media-id", media_type: "image", url: "/api/chat/files/image/photo.png", caption: "Published image" };
  let delivered = false;
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5XcAAAAASUVORK5CYII=", "base64");
  await page.route("**/api/chat/files/image/photo.png", (route) => route.fulfill({ contentType: "image/png", body: png }));
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: delivered ? [
    { id: 12, role: "assistant", content: media.caption, ts: Date.now() / 1000, ...media },
  ] : [] }));
  await page.goto("/webui/");
  await openWebChat(page);
  await page.evaluate((data) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "media", data } })), media);
  const image = page.locator(".message-list img");
  await expect(image).toHaveCount(1);
  await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBe(1);
  delivered = true;
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "turn_end", data: {} } })));
  await expect(page.locator('[data-message-key="msg-12-assistant"]')).toHaveCount(1);
  await expect(image).toHaveCount(1);
  await page.reload();
  await openWebChat(page);
  await expect(image).toHaveCount(1);
  await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBe(1);
  await page.screenshot({ path: test.info().outputPath("persisted-media.png") });
});

test("uploaded user media survives history loading and allows a failed image to retry", async ({ page }) => {
  await installEventStream(page);
  const url = "/api/chat/files/image/photo.png";
  let attempts = 0;
  await page.route("**/api/chat/files/image/photo.png", route => route.fulfill(++attempts === 1 ? { status: 404 } : {
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="90" height="80"></svg>',
  }));
  await page.route("**/api/chat/history*", route => route.fulfill({ json: [{
    id: 8, role: "user", content: "", ts: Date.now() / 1000,
    attachments: [{ media_type: "image", url, caption: "Photo" },
      { media_type: "file", url: "/api/chat/files/file/a.txt", caption: "Source.txt" }],
  }] }));
  await page.goto("/webui/");
  await openWebChat(page);
  const row = page.locator('[data-message-key="msg-8-user"]');
  await expect(row.getByRole("link", { name: "Source.txt" })).toHaveAttribute("href", "/api/chat/files/file/a.txt");
  await row.getByRole("button", { name: "Retry" }).click();
  await expect.poll(() => row.locator("img").evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(90);
  expect(attempts).toBe(2);
  await page.reload();
  await openWebChat(page);
  await expect(row.getByRole("button", { name: "Photo" })).toBeVisible();
  await expect(row.locator("img")).toHaveCount(1);
});

test("long user and assistant messages stay fully readable with code highlighted on scroll", async ({ page, context }, info) => {
  await installEventStream(page);
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const code = Array.from({ length: 30 }, (_, i) => `value_${i} = ${i}`).join("\n");
  const history = Array.from({ length: 20 }, (_, i) => ({ id: i + 1, role: i % 2 === 0 ? "user" : "assistant", ts: i + 1,
    content: `Example ${i + 1}\n\n\`\`\`python\n${code}\n\`\`\`\n\nHidden example\n\n\`\`\`python\nprint("revealed")\n\`\`\`` }));
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: history }));
  await page.goto("/webui/");
  await openWebChat(page);
  const list = page.locator(".message-list");
  const rows = list.locator("[data-message-key]");
  await expect(rows).toHaveCount(20);
  const latest = rows.last();
  await expect(list.getByRole("button", { name: /^(Expand|Collapse)$/ })).toHaveCount(0);
  for (const row of [rows.first(), latest]) {
    const bubble = row.locator(".message-bubble");
    expect(await bubble.evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThan(360);
    const bubbleBounds = await bubble.boundingBox();
    const lastBlockBounds = await row.locator("pre").last().boundingBox();
    expect(lastBlockBounds!.y + lastBlockBounds!.height).toBeLessThanOrEqual(bubbleBounds!.y + bubbleBounds!.height);
  }
  await expect(latest.locator("pre").last()).toBeInViewport();
  await expect(page.getByRole("button", { name: "Back to latest messages", exact: true })).toHaveCount(0);
  await expect(rows.first().locator(".shiki")).toHaveCount(0);
  const plainHeight = await rows.first().locator("pre").first().evaluate((element) => element.getBoundingClientRect().height);
  await expect(latest.locator("pre").last()).toHaveText('print("revealed")');
  await latest.locator("pre").last().scrollIntoViewIfNeeded();
  await expect(latest.locator(".shiki")).toHaveCount(2);
  const token = latest.locator(".shiki span[style]").last();
  const lightColor = await token.evaluate((element) => getComputedStyle(element).color);
  await expect(token).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  await page.screenshot({ path: info.outputPath("full-code-light.png") });
  await page.evaluate(() => { document.documentElement.classList.add("dark"); document.documentElement.dataset.theme = "dark"; });
  await expect.poll(() => token.evaluate((element) => getComputedStyle(element).color)).not.toBe(lightColor);
  await expect(token).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  await page.screenshot({ path: info.outputPath("full-code-dark.png") });
  await page.evaluate(() => { document.documentElement.classList.remove("dark"); document.documentElement.dataset.theme = "light"; });
  await list.evaluate((element) => element.scrollTo({ top: 0, behavior: "instant" }));
  await expect(rows.first().locator("pre").first()).toHaveClass(/\bshiki\b/);
  const highlightedHeight = await rows.first().locator("pre").first().evaluate((element) => element.getBoundingClientRect().height);
  expect(Math.abs(highlightedHeight - plainHeight)).toBeLessThan(1);
  await rows.first().getByRole("button", { name: "Copy", exact: true }).first().click();
  expect((await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n")).toBe(code);
  await rows.first().locator("pre").last().scrollIntoViewIfNeeded();
  await expect(rows.first().locator("pre").last()).toBeInViewport();
  await expect(rows.first().locator(".shiki")).toHaveCount(2);
  await page.screenshot({ path: info.outputPath("visible-code-history.png") });
});

test("chat pages load on demand, preserve the reading anchor and catch up beyond one missed page", async ({ page }) => {
  await installEventStream(page);
  const history = Array.from({ length: 240 }, (_, index) => ({ id: index + 1, role: "assistant", ts: index + 1,
    content: `Message ${index + 1}\n\n${"Historical context. ".repeat(20)}` }));
  const requests: { limit: number; before: number; after: number | null }[] = [];
  await page.route("**/api/chat/history*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const limit = Number(params.get("limit"));
    const before = Number(params.get("before_id") ?? Infinity);
    const after = params.has("after_id") ? Number(params.get("after_id")) : null;
    requests.push({ limit, before, after });
    const result = after != null ? history.filter((message) => message.id > after).slice(0, limit)
      : history.filter((message) => message.id < before).slice(-limit);
    return route.fulfill({ json: result });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const list = page.locator(".message-list");
  const rows = list.locator("[data-message-key]");
  await expect(rows).toHaveCount(40);
  await list.evaluate((element) => element.scrollTo({ top: 0, behavior: "instant" }));
  const earlier = list.getByRole("button", { name: "Load earlier messages" });
  await earlier.focus();
  await earlier.click({ trial: true });
  const anchor = rows.first();
  const key = await anchor.getAttribute("data-message-key");
  const anchorOffset = () => list.evaluate((element, anchorKey) => {
    const row = element.querySelector(`[data-message-key="${anchorKey}"]`)!;
    return row.getBoundingClientRect().top - element.getBoundingClientRect().top;
  }, key);
  const top = await anchorOffset();
  await earlier.click();
  await expect(rows).toHaveCount(80);
  await expect.poll(async () => Math.abs(await anchorOffset() - top)).toBeLessThan(8);
  for (let i = 241; i <= 333; i++) history.push({ id: i, role: "assistant", ts: i, content: `Recovered ${i}` });
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "turn_end", data: {} } })));
  await expect(rows).toHaveCount(173);
  await expect.poll(() => requests.some((request) => request.after === 320)).toBe(true);
  await expect.poll(async () => Math.abs(await anchorOffset() - top)).toBeLessThan(8);
  await page.getByRole("button", { name: "Back to latest messages" }).click();
  await expect(rows).toHaveCount(40);
  await expect(list.getByText("Recovered 333", { exact: true })).toBeInViewport();
  expect(requests.every((request) => request.limit === 40)).toBe(true);
  for (let i = 334; i <= 460; i++) history.push({ id: i, role: "assistant", ts: i, content: `Recovered ${i}` });
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "turn_end", data: {} } })));
  await expect(list.getByText("Recovered 460", { exact: true })).toBeAttached();
  await expect(rows).toHaveCount(120);
  await page.screenshot({ path: test.info().outputPath("bounded-chat-history.png") });
});

for (const mode of ["automatic", "manual"]) {
  test(`${mode} receipt checks settle an already loaded input cancelled on a different client`, async ({ page }) => {
    await installEventStream(page);
    await page.clock.install();
    let cid = "";
    let submissions = 0;
    let checks = 0;
    await page.route("**/api/chat/send", route => {
      cid = route.request().postDataJSON().message_id;
      submissions++;
      return route.fulfill({ json: { status: "queued", row_id: null, turn_id: "" } });
    });
    await page.route("**/api/chat/history*", route => {
      const after = Number(new URL(route.request().url()).searchParams.get("after_id"));
      return route.fulfill({ json: cid && after < 70 ? [
        { id: 70, cid, role: "user", content: "Check cancellation", ts: 1 },
      ] : [] });
    });
    await page.route("**/api/chat/receipt*", route => {
      expect(new URL(route.request().url()).searchParams.get("message_id")).toBe(cid);
      checks++;
      return route.fulfill({ json: { status: "cancelled", row_id: 70, turn_id: "" } });
    });
    await page.goto("/webui/");
    await openWebChat(page);
    const chat = page.getByRole("region", { name: "Web chat", exact: true });
    const input = chat.getByRole("textbox", { name: "Message", exact: true });
    await input.fill("Check cancellation");
    await chat.getByRole("button", { name: "Send", exact: true }).click();
    await expect(chat.locator('[data-message-key="msg-70-user"]')).toBeVisible();
    await input.fill("Preserve this draft");
    if (mode === "manual") await chat.getByRole("button", { name: "Check message status" }).click();
    else await page.clock.fastForward(10_500);
    await expect(chat.getByText("Cancelled", { exact: true })).toBeVisible();
    await expect(chat.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
    await page.clock.fastForward(21_000);
    await expect(input).toHaveValue("Preserve this draft");
    expect([checks, submissions]).toEqual([1, 1]);
  });
}

test("a closed connection recovers missed Web replies and runtime without reloading or resending", async ({ page }) => {
  let recovered = false;
  let messageId = "";
  let submissions = 0;
  let connections = 0;
  await page.route("**/api/chat/stream", (route) => {
    connections++;
    return recovered ? route.fulfill({ contentType: "text/event-stream", body: ": connected\n\n" })
      : route.fulfill({ status: 503, body: "Temporary connection loss" });
  });
  await page.route("**/api/chat/send", (route) => {
    const body = route.request().postDataJSON() as { message_id: string };
    messageId = body.message_id;
    submissions++;
    recovered = true;
    return route.fulfill({ json: { status: "ok" } });
  });
  await page.route("**/api/chat/history*", (route) => route.fulfill({ json: recovered ? [
    { id: 1, cid: messageId, role: "user", content: "Recover this reply", ts: 1 },
    { id: 2, role: "assistant", content: "Reply delivered while connection was closed", ts: 2 },
  ] : [] }));
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => route.fulfill({ json: { epoch: "recovery", revision: 1, runs: recovered ? [{
    id: "recovered", revision: 1, kind: "conversation", scope: "", origin_scope: "", parent_id: "", owner_id: "", actor: "", label: "Recovered execution", input: "",
    source: { channel: "webui", kind: "user", target: "web_user", session: "default", scope: "" },
    status: "completed", started_at: 1, updated_at: 2, ended_at: 2, entry_count: 0, truncated: false, entries: [],
  }] : [] } }));
  await page.goto("/webui/");
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Recover this reply");
  await chat.getByRole("button", { name: "Send", exact: true }).click();
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Keep my next draft");
  await expect(chat.getByText("Reply delivered while connection was closed", { exact: true })).toBeVisible({ timeout: 15000 });
  await expect(chat.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
  await expect(chat.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep my next draft");
  expect(submissions).toBe(1);
  await expect.poll(() => connections, { timeout: 10000 }).toBeGreaterThan(1);
});

test("a silent live stream reports staleness and reconnects without losing the draft", async ({ page }) => {
  await installEventStream(page);
  await page.clock.install();
  await page.goto("/webui/");
  await openWebChat(page);
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("Preserve during recovery");
  await closeWebChatOverlay(page);
  const initialConnections = await page.evaluate(() => Number(Reflect.get(window, "testStreamConnections")));
  await page.clock.runFor(85_000);
  for (let attempt = 0; attempt < 20; attempt++) {
    if ((await page.locator(".activity-connection").textContent())?.includes("No recent live updates")) break;
    await page.clock.runFor(1000);
  }
  await expect(page.getByRole("region", { name: "Global execution", exact: true })).toContainText("No recent live updates");
  await page.clock.runFor(5010);
  await expect.poll(() => page.evaluate(() => Reflect.get(window, "testStreamConnections"))).toBe(initialConnections + 1);
  await openWebChat(page);
  await expect(input).toHaveValue("Preserve during recovery");
  await closeWebChatOverlay(page);
  await expect(page.getByRole("button", { name: "Synchronize live activity", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Synchronize live activity", exact: true }).click();
  await expect.poll(() => page.evaluate(() => Reflect.get(window, "testStreamConnections"))).toBe(initialConnections + 2);
  await openWebChat(page);
  await expect(input).toHaveValue("Preserve during recovery");
});

test("accepted messages remain visible while global decisions have no execution records", async ({ page }) => {
  await installEventStream(page);
  await page.clock.install();
  let submissions = 0;
  let snapshots = 0;
  let statusUnavailable = false;
  await page.route("**/api/status/", (route) => statusUnavailable ? route.fulfill({ status: 503, json: { detail: "Status unavailable" } })
    : route.fulfill({ json: { ready: true, status: { mind_phase: "deciding", queue_size: 0 } } }));
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: {
    pending_messages: [{ scope: "user_webui:web_user", adapter_key: "webui", preview: "Check the pending work" }], general_tasks: [],
  } }));
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => {
    snapshots++;
    return route.fulfill({ json: { epoch: "pending", revision: 0, runs: [] } });
  });
  await page.route("**/api/chat/send", (route) => { submissions++; return route.fulfill({ json: { status: "ok" } }); });
  await page.goto("/webui/");
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Check the pending work");
  await chat.getByRole("button", { name: "Send", exact: true }).click();
  await expect(chat.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Keep the next draft");
  await expect.poll(() => snapshots).toBeGreaterThan(1);
  await closeWebChatOverlay(page);
  const runtime = page.getByRole("complementary", { name: "Runtime status and pending messages", exact: true });
  await expect(runtime).toContainText("Agent currently: Deciding");
  await expect(runtime).toContainText("1 message conversations");
  await expect(runtime).toContainText("1 Web conversations are awaiting execution feedback");
  const bounds = await runtime.boundingBox();
  expect(bounds).not.toBeNull();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.screenshot({ path: test.info().outputPath("runtime-pending.png") });
  await page.clock.fastForward(130_000);
  await expect.poll(() => snapshots).toBeGreaterThan(2);
  await openWebChat(page);
  await expect(chat.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
  await expect(chat.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep the next draft");
  expect(submissions).toBe(1);
  await closeWebChatOverlay(page);
  statusUnavailable = true;
  await page.getByRole("button", { name: "Synchronize live activity", exact: true }).click();
  await expect(runtime).toContainText("Runtime status unavailable");
  statusUnavailable = false;
  await page.getByRole("button", { name: "Synchronize live activity", exact: true }).click();
  await expect(runtime).toContainText("Agent currently: Deciding");
});

test("runtime facts recover other channel work when heartbeats arrive but activity frames are missing", async ({ page }) => {
  await installEventStream(page);
  await page.clock.install();
  let started = false;
  let snapshots = 0;
  const run: ActivityRun = {
    id: "other-project", revision: 1, kind: "conversation", scope: "group_qq:42", origin_scope: "", parent_id: "", owner_id: "", actor: "", label: "Inspect other project", input: "",
    source: { channel: "qq", kind: "group", target: "42", session: "", scope: "group_qq:42" }, status: "running", can_stop: true,
    started_at: Date.now() / 1000, updated_at: Date.now() / 1000, ended_at: null, entry_count: 1, truncated: false,
    entries: [{ id: "progress", kind: "text", ts: Date.now() / 1000, content: "Other project progress recovered" }],
  };
  await page.route("**/api/status/", (route) => route.fulfill({ json: { ready: true, status: { mind_phase: started && run.status === "running" ? "llm_calling" : "idle", queue_size: 0 } } }));
  await page.route(/\/api\/workspace\/activity(?:\?.*)?$/, (route) => {
    snapshots++;
    return route.fulfill({ json: { epoch: "other", revision: started ? run.revision : 0, runs: started ? [run] : [] } });
  });
  await page.goto("/webui/");
  await expect(page.getByText("No execution records yet", { exact: true })).toBeVisible();
  started = true;
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "ping", data: {} } })));
  await page.clock.runFor(5000);
  const runtime = page.getByRole("complementary", { name: "Runtime status and pending messages", exact: true });
  await expect(runtime).toContainText("Agent currently: LLM Calling");
  await page.clock.runFor(35_000);
  await expect(page.getByText("Other project progress recovered", { exact: true })).toBeVisible();
  await expect(runtime).toHaveCount(0);
  const recoveredRequests = snapshots;
  for (let index = 0; index < 20; index++) {
    run.revision++;
    await page.evaluate((frame) => window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "activity", data: frame } })), { epoch: "other", run });
    await page.clock.runFor(1000);
  }
  expect(snapshots).toBe(recoveredRequests);
  Object.assign(run, { revision: run.revision + 1, status: "completed", can_stop: false, ended_at: Date.now() / 1000 });
  await page.clock.runFor(15_000);
  await expect(page.getByRole("button", { name: "Stop execution", exact: true })).toHaveCount(0);
  expect(snapshots).toBeGreaterThan(recoveredRequests);
});


test("many conversations remain searchable with active tab visible and drafts intact", async ({ page }, info) => {
  await page.addInitScript(() => {
    localStorage.setItem("anelf:chats", JSON.stringify(Array.from({ length: 24 }, (_, index) => ({
      chat_id: `session-${index}`, title: `Project conversation ${index}`, last_ts: index + 1, message_count: 0,
    }))));
    localStorage.setItem("anelf:activeChatId", "session-23");
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const tabs = page.locator(".chat-tabs");
  const activeVisible = () => tabs.locator('[role="group"]').evaluate((element) => {
    const selected = element.querySelector('[aria-pressed="true"]')?.getBoundingClientRect();
    const bounds = element.getBoundingClientRect();
    return !!selected && selected.left >= bounds.left - 1 && selected.right <= bounds.right + 1;
  });
  await expect.poll(activeVisible).toBe(true);
  await expect(tabs.getByRole("button", { name: "New", exact: true })).toBeInViewport();
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Keep this session draft");
  await tabs.getByRole("button", { name: "All conversations", exact: true }).click();
  const picker = page.getByRole("dialog", { name: "All conversations", exact: true });
  await picker.getByRole("textbox").fill("conversation 2");
  await picker.getByRole("button", { name: "Project conversation 2", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("");
  await expect.poll(activeVisible).toBe(true);
  await tabs.getByRole("button", { name: "All conversations", exact: true }).click();
  await picker.getByRole("textbox").fill("conversation 23");
  await picker.getByRole("button", { name: "Project conversation 23", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep this session draft");
  await expect.poll(activeVisible).toBe(true);
  await page.screenshot({ path: info.outputPath("conversation-overflow.png"), animations: "disabled" });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("chat context distinguishes a cache miss from missing usage without reusing a previous hit", async ({ page }) => {
  await installEventStream(page);
  await page.goto("/webui/");
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  const usage = (cached: number, observable?: boolean, threshold = 1000) => page.evaluate((data) => {
    window.dispatchEvent(new CustomEvent("test-activity", { detail: { event: "context_usage", data } }));
  }, { chat_id: "default", tokens: 100, threshold, window: threshold * 2, percent: threshold ? 10 : null,
    ...(cached ? { route: { model_id: "key/backup", requested: "plan/first", provider_id: "key", billing: "metered", fallback: true } } : {}),
    cache_read_input_tokens: cached, cache_hit_rate: cached / 100, cache_observable: observable, reasoning_effort: "high" });
  const chip = chat.getByRole("button", { name: /Context 10%/ });
  await usage(72);
  await expect(chip).toContainText("cache 72%");
  await expect(chip).toContainText("Fallback");
  await expect(chip).toHaveAttribute("title", /plan\/first → key\/backup · Metered/);
  await usage(0, true);
  await expect(chip).not.toContainText("Fallback");
  await expect(chip).toContainText("cache 0%");
  await usage(0, false);
  await expect(chip).not.toContainText("cache");
  await expect(chip).toContainText("Thinking High");
  await usage(0, true, 0);
  const tokens = chat.getByRole("button", { name: /Context 100 tokens/ });
  await expect(tokens).toContainText("cache 0%");
  await expect(tokens).toContainText("Thinking High");
});

test("Judgment and model progress settle on the matching terminal delta even when the history read is late", async ({ page }) => {
  await installEventStream(page);
  let phase = "replying";
  let cid = "";
  let statusReads = 0;
  await page.route("**/api/status/", (route) => {
    statusReads++;
    return route.fulfill({ json: { ready: true, status: { mind_phase: phase, queue_size: 0 } } });
  });
  await page.route("**/api/status/thinking", (route) => route.fulfill({ json: { pending_messages: [], general_tasks: [] } }));
  await page.route("**/api/chat/send", (route) => {
    cid = route.request().postDataJSON().message_id;
    return route.fulfill({ json: { ok: true } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const chat = page.getByRole("region", { name: "Web chat", exact: true });
  const stop = chat.getByRole("button", { name: "Stop", exact: true });
  const emit = (event: string, data: unknown) => page.evaluate((detail) => {
    window.dispatchEvent(new CustomEvent("test-activity", { detail }));
  }, { event, data });
  await chat.getByRole("textbox", { name: "Message", exact: true }).fill("Test request");
  await chat.getByRole("button", { name: "Send", exact: true }).click();
  await expect.poll(() => cid).toBeTruthy();
  const ts = Date.now() / 1000;
  const hook = { id: "route", kind: "hook", name: "memory.route", mode: "sync", status: "running",
    scope: "", source: "internal", event: "context_prepare", phase: "judgment", ts, detail: "", duration_ms: 0 };
  const run = { id: "turn", message_id: cid, revision: 1, kind: "conversation", scope: "", origin_scope: "", label: "Test request",
    parent_id: "", owner_id: "", actor: "", input: "", status: "running", can_stop: true, started_at: ts, updated_at: ts,
    ended_at: null, source: { channel: "webui", kind: "user", session: "default", target: "web_user", scope: "" },
    entries: [hook], entry_count: 1, truncated: false };
  const epoch = "test";
  await emit("activity", { epoch, run });
  await expect(chat.getByText("Assessing the request", { exact: false })).toBeVisible();
  const model = { id: "model", kind: "model", name: "Actual model", ts, status: "done", reasoning_effort: "high", duration_ms: 1300,
    usage: { total_input_tokens: 100, cache_observable: true, cache_read_input_tokens: 70 } };
  await emit("activity", { epoch, run: { ...run, revision: 2, entries: [{ ...hook, status: "done", duration_ms: 320 }, model] } });
  await emit("turn_end", { chat_id: "default", message_id: cid });
  await expect(chat.getByText("Finishing this turn", { exact: false })).toBeVisible();
  await expect(stop).toBeVisible();
  await emit("activity_delta", { epoch, base_revision: 2, run: { id: run.id, revision: 3, status: "completed",
    ended_at: ts + 1.7, can_stop: false }, entries: [], appends: [] });
  await expect(stop).toHaveCount(0, { timeout: 1800 });
  await expect(chat.getByRole("button", { name: "Send", exact: true })).toBeVisible();
  const previousReads = statusReads;
  phase = "idle";
  await emit("runtime_idle", {});
  await expect.poll(() => statusReads, { timeout: 1800 }).toBeGreaterThan(previousReads);
  await closeWebChatOverlay(page);
  await expect(page.getByRole("complementary", { name: "Runtime status and pending messages" })).toHaveCount(0);
  await expect(page.locator(".activity-model").getByText("Thinking High", { exact: true })).toBeVisible();
  await expect(page.locator(".activity-model").getByText("Cached 70%", { exact: true })).toBeVisible();
});

test("an unavailable memory setting can retry without replacing the conversation or its draft", async ({ page }) => {
  let available = false;
  await page.route("**/api/chat/memory-mode?*", route => available
    ? route.fulfill({ json: "read-only" })
    : route.fulfill({ status: 503, json: { detail: "Memory temporarily unavailable" } }));
  await page.goto("/webui/");
  await openWebChat(page);
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  await message.fill("Keep this draft");
  const retry = page.getByRole("button", { name: /Long-term memory.*Retry/ });
  await expect(retry).toBeVisible();
  available = true;
  await retry.click();
  await expect(page.getByRole("combobox", { name: "Long-term memory" })).toHaveValue("read-only");
  await expect(message).toHaveValue("Keep this draft");
});
