import { expect, test } from "./fixtures";

test("merging memories keeps the draft and requires review of changed sources", async ({ page }, info) => {
  let current = 1;
  let attempts = 0;
  await page.route("**/api/memory/timeline?*", route => route.fulfill({
    status: 503, json: { detail: "Timeline unavailable" },
  }));
  await page.route("**/api/memory/ltm/paginated?*", route => route.fulfill({ json: { pages: 1, total: 3, items: [
    { id: 1, type: "semantic", content: current === 1 ? "Delivery on Friday" : "Delivery on Monday", version: current },
    { id: 2, type: "permanent", content: "Keep this record", version: 1, merge_blocked: true },
    { id: 3, type: "semantic", content: "Protected record", version: 1, merge_blocked: true },
  ] } }));
  await page.route("**/api/memory/ltm/search?*", route => route.fulfill({ json: [
    { id: "mem:8", source: "memory", memory_type: "semantic", snippet: "Blue cover", version: 4, score: 0.9 },
  ] }));
  await page.route("**/api/memory/ltm/1/source", route => route.fulfill({
    json: { status: "active", reference: "mem:1", content: "Delivery on Monday", version: 2 },
  }));
  await page.route("**/api/memory/ltm/merge", route => {
    attempts++;
    const body = route.request().postDataJSON();
    expect(body.ids).toEqual([1, 8]);
    expect(body.expected_versions).toEqual({ 1: attempts === 1 ? 1 : 2, 8: 4 });
    if (attempts === 1) {
      current = 2;
      return route.fulfill({ status: 409, json: { detail: { changed_ids: [1] } } });
    }
    if (attempts === 2) return route.fulfill({ json: { error: "Merge failed" } });
    expect(body.content).toBe("Blue cover on Monday");
    return route.fulfill({ json: { ok: true, keep_id: 1, merged_from: [8] } });
  });

  await page.goto("/webui/memory?tab=ltm");
  const select = (id: number) => page.getByRole("checkbox", { name: "Select memory " + id, exact: true });
  await expect(select(2)).toBeDisabled();
  await expect(select(3)).toBeDisabled();
  await select(1).check();
  const search = page.getByPlaceholder("Search memories...");
  await search.fill("cover");
  await search.press("Enter");
  await select(8).check();
  await page.getByRole("button", { name: "Merge (2)" }).click();
  const draft = page.getByPlaceholder("Enter merged content...");
  const submit = page.getByRole("button", { name: "Merge", exact: true });
  await draft.fill("Blue cover on Friday");
  await submit.click();
  await expect(page.getByRole("alert").filter({ hasText: "Timeline unavailable" })).toBeVisible();
  await expect(page.getByText("Delivery on Monday")).toBeVisible();
  await expect(draft).toHaveValue("Blue cover on Friday");
  await expect(submit).toBeDisabled();
  await page.screenshot({ path: info.outputPath("merge-review.png") });
  await page.getByRole("button", { name: "Use version 2" }).click();
  await draft.fill("Blue cover on Monday");
  await submit.click();
  await expect(page.getByRole("alert").filter({ hasText: "Merge incomplete" })).toBeVisible();
  await expect(draft).toHaveValue("Blue cover on Monday");
  await expect(select(8)).toBeChecked();
  await submit.click();
  await expect(draft).toHaveCount(0);
  await expect(select(8)).not.toBeChecked();
  expect(attempts).toBe(3);
});
