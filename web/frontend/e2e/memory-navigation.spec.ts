import { expect, mockApi, test } from "./fixtures";

test("the conversation directory searches stored messages and restores the result after reading", async ({ page, isMobile }, info) => {
  const scope = "archive:项目 & A/42";
  const keyword = "Budget";
  const timestamp = 1788000000000000000;
  const queries: string[] = [];
  let deletions = 0;
  const match = { id: 9, role: "assistant", ts_ns: timestamp, cursor_ts: String(timestamp),
    content: "[uid:7]## Budget decision\n\n|Phase|Cost|\n|---|---|\n|Design|12|",
    display_content: "## Budget decision\n\n|Phase|Cost|\n|---|---|\n|Design|12|" };
  await page.route("**/api/memory/conversations/scopes?*", route => {
    const searching = new URL(route.request().url()).searchParams.get("q") === keyword;
    return route.fulfill({ json: [
      { scope_type: "group", scope_id: scope, count: searching ? 1 : 49, last_ts: timestamp, preview: "Budget review for the next release" },
      ...(searching ? [] : [{ scope_type: "user", scope_id: "Support", count: 3, last_ts: timestamp, preview: "Service notes" }]),
    ] });
  });
  await page.route("**/api/memory/conversations?*", route => {
    const params = new URL(route.request().url()).searchParams;
    expect(params.get("scope_id")).toBe(scope);
    expect(params.get("scope_type")).toBe("group");
    queries.push(params.toString());
    return route.fulfill({ json: [match] });
  });
  await page.route("**/api/memory/conversations/9/context?*", route => {
    expect(new URL(route.request().url()).searchParams.get("scope_id")).toBe(scope);
    return route.fulfill({ json: [{ id: 8, role: "user", ts_ns: timestamp, cursor_ts: String(timestamp), content: "How much can we spend?" }, match] });
  });
  await page.route("**/api/memory/conversations/9", route => { deletions++; return route.fulfill({ json: { status: "ok" } }); });
  await page.goto("/webui/memory");
  await page.getByRole("link", { name: /Find a message and read its conversation/ }).click();
  const search = page.getByRole("textbox", { name: "Search conversation IDs or messages" });
  await search.fill(keyword);
  await search.press("Enter");
  const result = page.getByRole("link").filter({ hasText: scope });
  await expect(result).toContainText("1 matching message");
  expect(queries).toHaveLength(0);
  await page.screenshot({ path: info.outputPath("conversation-directory.png") });
  await result.click();
  await expect(page.getByRole("heading", { name: scope })).toBeFocused();
  await expect(page.getByRole("table")).toContainText("Design");
  await expect(page.getByRole("heading", { name: "Budget decision" }).locator("mark")).toHaveText(keyword);
  expect(new URLSearchParams(queries[queries.length - 1]).get("q")).toBe(keyword);
  await page.getByRole("button", { name: "Surrounding messages" }).click();
  const context = page.getByRole("dialog", { name: "Surrounding messages" });
  await expect(context).toContainText("How much can we spend?");
  await expect(context.locator("article[aria-current=true]")).toContainText("Budget decision");
  await context.getByRole("button", { name: "Close", exact: true }).click();
  await expect(context).toBeHidden();
  await page.getByRole("button", { name: "Original record" }).click();
  await expect(page.getByText(/\[uid:7\]/)).toBeVisible();
  await page.getByRole("button", { name: "Date range" }).click();
  await page.getByLabel("From", { exact: true }).fill("2026-08-01");
  await page.getByLabel("To", { exact: true }).fill("2026-08-31");
  await expect.poll(() => new URLSearchParams(queries[queries.length - 1]).has("ts_until")).toBe(true);
  await page.getByRole("button", { name: "Delete message" }).click();
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("dialog", { name: "Delete message" })).toBeHidden();
  expect(deletions).toBe(0);
  if (isMobile) await page.setViewportSize({ width: 360, height: 780 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("conversation-reader.png") });
  await page.getByRole("link", { name: "Conversation List" }).click();
  await expect(search).toHaveValue(keyword);
  await expect(result).toBeFocused();
  await result.click();
  await page.reload();
  await expect(page.getByRole("table")).toBeVisible();
  await page.goBack();
  await expect(search).toHaveValue(keyword);
});

test("archive reads channel attachments without contacting their hosts until requested", async ({ page, isMobile }, info) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 780 });
  const stamp = 1788000000000000000;
  const url = "https://cdn.example.test/download?fileid=picture&sig=" + "x".repeat(180);
  const body = "\n引用内容：Earlier message\nLook [at_uid:32]\n[media_type:image][media_path:" + url + "]"
    + "\n[media_type:image][media_path:https://cdn.example.test/expired][media_hint:web_download(url=media_path)]";
  const content = "[channel:sample][uid:7][name:Robin][reply_to:11]" + body;
  const photo = "/api/chat/files/image/local.png";
  const hits: string[] = [];
  const image = { contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="90"><rect width="120" height="90" fill="teal"/></svg>' };
  await page.route("https://**/*", route => {
    hits.push(route.request().url());
    return route.fulfill(route.request().url() === url ? image : { status: 410 });
  });
  await page.route("**/api/chat/files/image/local.png", route => route.fulfill(image));
  await page.route("**/api/memory/conversations/scopes?*", route => route.fulfill({ json: [
    { scope_type: "group", scope_id: "Sample", count: 3, last_ts: stamp, preview: body.slice(0, 140) },
  ] }));
  const rows = [
    { id: 8, role: "assistant", content: "`[at_uid:example]`", ts_ns: stamp, cursor_ts: String(stamp) },
    { id: 9, role: "user", content: "[channel:sample][uid:32][name:Ari]\n[media_type:image][media_path:/local/a.png]",
      display_content: "\n[media_type:image][media_path:/local/a.png]", ts_ns: stamp, cursor_ts: String(stamp),
      uploads: { "/local/a.png": { media_type: "image", url: photo, caption: "local.png" } },
      media: { media_type: "image", url: photo, caption: "A picture" } },
    { id: 10, role: "user", content, display_content: body, ts_ns: stamp, cursor_ts: String(stamp) },
  ];
  await page.route("**/api/memory/conversations?*", route => route.fulfill({ json: rows }));
  await page.goto("/webui/memory?tab=conv");
  const entry = page.getByRole("link").filter({ hasText: "Sample" });
  await expect(entry).toContainText("Image");
  await expect(entry).not.toContainText("media_path");
  await entry.click();
  const row = page.locator('[data-history-message="10"]');
  const gallery = row.getByRole("list", { name: "Attachments" });
  await expect(row.locator("header")).toContainText("Robin");
  await expect(row.locator("blockquote")).toHaveText("Earlier message");
  await expect(row).toContainText("Look @Ari");
  await expect(row.getByTitle("32", { exact: true })).toHaveText("@Ari");
  await expect(row).not.toContainText(/media_|fileid=|web_download/);
  await expect(page.locator('[data-history-message="8"] code')).toHaveText("[at_uid:example]");
  await expect(page.locator('[data-history-message="9"] img')).toHaveAttribute("alt", "Preview local.png");
  await expect(gallery.getByRole("listitem")).toHaveCount(2);
  expect(hits).toEqual([]);
  expect(await row.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("conversation-attachments.png") });
  const preview = gallery.getByRole("button", { name: "Preview Image 1" });
  await preview.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Image preview" });
  await expect.poll(() => dialog.locator("img").evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(120);
  expect(hits).toEqual([url]);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await gallery.getByRole("button", { name: "Preview Image 2" }).click();
  await expect(dialog).toContainText("Media failed to load");
  await dialog.getByRole("button", { name: "Retry" }).click();
  await expect.poll(() => hits.length).toBe(3);
  await page.keyboard.press("Escape");
  await row.getByRole("button", { name: "Original record" }).click();
  await expect(row.locator("pre")).toBeInViewport({ ratio: 0.95 });
  expect(await row.locator("pre").textContent()).toBe(content);
  expect(await row.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  const filter = page.getByRole("textbox", { name: "Search this conversation" });
  await filter.fill("fileid");
  await filter.press("Enter");
  await expect(row).toContainText("Match in original");
  await row.getByRole("button", { name: "Original record" }).click();
  await expect(row.locator("pre mark")).toBeInViewport();
});

test("earlier history keeps the same message in view and preserves the exact timestamp cursor", async ({ page }) => {
  const stamp = "1788000000000000009";
  const rows = Array.from({ length: 45 }, (_, index) => ({ id: index + 1, role: "user",
    content: "Reading entry " + (index + 1), ts_ns: Number(stamp), cursor_ts: stamp }));
  await page.route("**/api/memory/conversations?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const id = params.get("before_id");
    if (id) {
      expect(id).toBe("6");
      expect(params.get("before_ts_ns")).toBe(stamp);
    }
    return route.fulfill({ json: rows.filter(row => !id || row.id < Number(id)).slice(-Number(params.get("limit"))) });
  });
  await page.goto("/webui/memory?tab=conv&scope_type=user&scope_id=Archive");
  const earlier = page.getByRole("button", { name: "Load earlier" });
  await earlier.scrollIntoViewIfNeeded();
  const retained = page.locator('[data-history-message="6"] article');
  const top = await retained.evaluate(el => el.getBoundingClientRect().top);
  await earlier.click();
  await expect(page.getByRole("article")).toHaveCount(45);
  await expect.poll(() => retained.evaluate((el, previousTop) => Math.abs(el.getBoundingClientRect().top - previousTop), top)).toBeLessThanOrEqual(1);
  await expect(earlier).toHaveCount(0);
});

test("indexed documents filter by name and open their source only on demand", async ({ page }) => {
  const reference = "anelf-ref:file/uploads/report.md";
  const requests: string[] = [];
  await page.route("**/api/memory/documents", route => route.fulfill({ json: ["report.md", "plan.xlsx"].map(name => ({
    reference, name, path: "uploads/docs/" + name, stale: name === "plan.xlsx", size: 2048, indexed_at: 1788000000, chunks: 4,
  })) }));
  await page.route("**/api/memory/navigation?*", route => {
    requests.push(new URL(route.request().url()).searchParams.get("reference") ?? "");
    return route.fulfill({ json: { status: "available", resource: { name: "Report source" }, citations: [], coverage: "indexed" } });
  });
  await page.goto("/webui/memory?tab=docs");
  await expect(page.getByRole("article")).toHaveCount(2);
  await expect(page.getByText("Index stale · Recall paused")).toHaveCount(1);
  await page.getByRole("searchbox").fill("plan");
  await expect(page.getByRole("article")).toHaveCount(1);
  expect(requests).toEqual([]);
  await page.getByRole("button", { name: /^plan\.xlsx/ }).click();
  const source = page.getByRole("dialog", { name: "plan.xlsx" });
  await expect(source).toContainText("Report source");
  await expect(source).toContainText("last successful index");
  expect(requests).toEqual([reference]);
  await source.getByRole("button", { name: "Close", exact: true }).click();
  await expect(source).toBeHidden();
  await page.getByRole("button", { name: "Delete plan.xlsx" }).click();
  await expect(page.getByRole("dialog", { name: "Delete Document" })).toContainText("plan.xlsx");
  await page.getByRole("button", { name: "Cancel" }).click();
});

test("empty graph filters remain reversible and report their coverage without writing", async ({ page }) => {
  const nodes = ["Ada", "Northstar"].map((label, i) => ({ id: i + 1, label, node_key: "thing:" + label, node_type: "thing" }));
  const edge = { id: 1, subject: nodes[0], object: nodes[1], predicate: "works_for", origin: "web_ui",
    strength: 0.8, symmetric: false, verification: "pending", source_memory_id: 7, source_version: 3,
    metadata: { verification: { status: "verified", source_version: 2 } } };
  const stats = { nodes: 3, edges: 1, node_types: { thing: 3 }, top_predicates: { works_for: 1 } };
  const writes: string[] = [];
  await page.route("**/api/memory/graph*", route => {
    if (route.request().method() !== "GET") writes.push(route.request().method());
    const filtered = new URL(route.request().url()).searchParams.has("origin");
    return route.fulfill({ json: { stats, nodes: filtered ? [] : nodes, edges: filtered ? [] : [edge] } });
  });
  await page.goto("/webui/memory?tab=graph");
  await expect(page.getByText("Showing 2 of 3 nodes · 1 of 1 relations")).toBeVisible();
  const origin = page.getByRole("combobox", { name: "All origins" });
  await origin.selectOption("heartbeat_extract");
  await expect(page.getByText("No matches in this graph view")).toBeVisible();
  await expect(origin).toBeVisible();
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(origin).toHaveValue("");
  await expect(page.getByText("Showing 2 of 3 nodes · 1 of 1 relations")).toBeVisible();
  await page.getByTitle("thing:Ada", { exact: true }).click();
  await expect(page.getByText("Reviewed at v2 · current source v3", { exact: false })).toBeVisible();
  expect(writes).toEqual([]);
});

test("a tag opens its source on demand and distinguishes an unfinished index from an empty one", async ({ page, context }) => {
  const tag = "project:珊舟 & A/42";
  const reference = "anelf-ref:tag/" + encodeURIComponent(tag);
  const requests: string[] = [];
  let indexed = false;
  await mockApi(context);
  await context.route("**/api/memory/navigation?**", route => {
    const ref = new URL(route.request().url()).searchParams.get("reference") ?? "";
    requests.push(ref);
    return route.fulfill({ json: { status: "available", reference: ref, resource: { label: tag },
      citations: [], coverage: indexed ? "indexed" : "partial" } });
  });
  await page.route("**/api/memory/ltm/paginated?**", route => route.fulfill({ json: { pages: 1, total: 1,
    items: [{ id: "9007199254740993", version: 1, type: "episodic", content: "Dock report", tags: [tag] }] } }));
  await page.goto("/webui/memory?tab=ltm");
  const record = page.getByRole("link", { name: /mem:9007199254740993/ });
  await expect(record).toHaveAttribute("href", "/webui/memory?tab=ltm&memory=9007199254740993");
  expect(requests).toEqual([]);

  const [source] = await Promise.all([context.waitForEvent("page"), page.getByRole("link", { name: tag }).click()]);
  await expect(source.getByText("Some references are still being indexed.")).toBeVisible();
  await expect(source.getByText("No references on this page.")).toHaveCount(0);
  expect(requests).toEqual([reference]);
  indexed = true;
  await source.reload();
  await expect(source.getByText("No references on this page.")).toBeVisible();
  await expect(source.getByText("Some references are still being indexed.")).toHaveCount(0);
  await source.getByRole("link", { name: "View long-term memory list" }).click();
  await expect(source).toHaveURL(/\/memory\?tab=ltm$/);
});

test("memory distribution opens a filtered page and only submitted drafts run a global search", async ({ page }) => {
  const searches: string[] = [];
  await page.route("**/api/memory/health", route => route.fulfill({ json: { total_memories: 51, type_counts: { semantic: 51 } } }));
  await page.route("**/api/memory/ltm/paginated?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const content = `${params.get("memory_type")} page ${params.get("page")}`;
    return route.fulfill({ json: { items: [{ id: 9, content, type: "semantic" }], pages: 2, total: 51 } });
  });
  await page.route("**/api/memory/ltm/search?*", route => {
    const query = new URL(route.request().url()).searchParams.get("query") ?? "";
    searches.push(query);
    if (searches.length === 2) return route.fulfill({ status: 409, json: { detail: "Index unavailable" } });
    return route.fulfill({ json: [{ id: "doc:12", source: "file", snippet: `Match for ${query}`, score: 0.8 }] });
  });
  await page.goto("/webui/memory");
  await page.getByRole("link", { name: /Semantic.*51/ }).click();
  await expect(page.getByRole("combobox", { name: "Memory type" })).toHaveValue("semantic");
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page.getByText("semantic page 2")).toBeVisible();
  const search = page.getByPlaceholder("Search memories...");
  await search.fill("release");
  await search.press("Enter");
  await expect(page.getByText("Match for release", { exact: true })).toBeVisible();
  await search.pressSequentially(" plan");
  await search.dispatchEvent("compositionstart");
  await search.press("Enter");
  await search.dispatchEvent("compositionend");
  await expect(page.getByText("Match for release", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Search all sources" }).click();
  await expect(page.getByText("Index unavailable")).toBeVisible();
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText("Match for release plan")).toBeVisible();
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(page.getByText("semantic page 2")).toBeVisible();
  expect(searches).toEqual(["release", "release plan", "release plan"]);
});
