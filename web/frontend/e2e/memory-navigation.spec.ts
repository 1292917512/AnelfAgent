import { expect, mockApi, test } from "./fixtures";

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
