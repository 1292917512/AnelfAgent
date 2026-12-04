import { expect, mockApi, test } from "./fixtures";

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
