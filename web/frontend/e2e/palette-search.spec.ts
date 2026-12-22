import { test, expect } from "./fixtures";

test("configuration search ranks all fields while keeping a broad query small", async ({ page }) => {
  const items = Array.from({ length: 600 }, (_, i) => ({
    key: "test_" + i, title: "Limit " + i, description: "Maximum entries", type: "integer",
    value: 50, default: 50, editable: true, value_source: "default", min: 0, max: 1000,
  }));
  await page.route("**/api/config/meta", route => route.fulfill({ json: { groups: [{ group: "mind/core", items }] } }));
  let releaseSearch!: () => void;
  const delayed = new Promise<void>(resolve => { releaseSearch = resolve; });
  await page.route("**/api/search/global**", async route => {
    const query = new URL(route.request().url()).searchParams.get("q");
    if (query === "test_569") await delayed;
    const files = query === "test_569" ? [{ path: "late-result.md", match: "content" }] : [];
    await route.fulfill({ json: { query, memory: [], files, logs: [], conversations: [] } });
  });
  await page.goto("/webui/");
  await page.getByRole("button", { name: "Command Palette", exact: true }).click();
  const dialog = page.locator(".command-palette");
  const input = dialog.getByRole("combobox");
  await input.fill("max");
  const settings = dialog.getByRole("option").filter({ hasText: "Maximum entries" });
  await expect(settings.first()).toBeVisible();
  const initial = await settings.count();
  expect(initial).toBeLessThan(50);
  await dialog.getByRole("option", { name: /Show more settings/ }).click();
  await expect(settings.nth(initial)).toBeVisible();
  await expect(input).toBeFocused();
  await input.fill("test_569");
  const exact = settings.filter({ hasText: /test_569$/ });
  await expect(exact).toBeVisible();
  await expect(dialog.getByRole("option", { name: /Show more settings/ })).toHaveCount(0);
  await input.press("Home");
  await expect(exact).toHaveAttribute("aria-selected", "true");
  releaseSearch();
  await expect(dialog.getByText("late-result.md")).toBeVisible();
  await expect(exact).toHaveAttribute("aria-selected", "true");
  await input.press("Enter");
  await expect(page).toHaveURL(/\/config\?key=test_569$/);
  await expect(page.locator("#config-item-test_569")).toBeVisible();
});

test("identical excerpts open their own original memory or note, including large record IDs", async ({ page }) => {
  const reference = "mem:9007199254740993";
  const entry = { snippet: "Shared decision", memory_type: "semantic", tags: [], score: 0.9 };
  const memory = [
    { ...entry, id: "mem:12", source: "memory", reference: "mem:12" },
    { ...entry, id: reference, source: "memory", reference },
    { ...entry, id: "note-1", source: "file", path: "memory/events/2026-01-02.md", start_line: 4 },
  ];
  await page.route("**/api/search/global**", route => route.fulfill({ json: { memory, files: [], logs: [], conversations: [] } }));
  await page.route("**/api/memory/ltm/9007199254740993/source", route => route.fulfill({ json: {
    status: "active", reference, content: "Full decision", memory_type: "semantic", importance: 0.8,
    tags: [], source: "webui", version: 1, timestamp: 0, provenance: {}, sensitivity: "normal",
  } }));
  await page.goto("/webui/");
  for (const item of [reference, "memory/events/2026-01-02.md"]) {
    await page.getByRole("button", { name: "Command Palette", exact: true }).click();
    const dialog = page.locator(".command-palette");
    await dialog.getByRole("combobox").fill("case-record-990");
    const results = dialog.getByRole("option").filter({ hasText: "Shared decision" });
    await expect(results).toHaveCount(3);
    await expect(dialog.getByText("No results found")).toHaveCount(0);
    if (item === reference) {
      await expect(results.first()).toHaveAttribute("aria-selected", "true");
      await dialog.getByRole("combobox").press("ArrowDown");
      await expect(results.filter({ hasText: item })).toHaveAttribute("aria-selected", "true");
      await dialog.getByRole("combobox").press("Enter");
      await expect(page).toHaveURL(/\/memory\?tab=ltm&memory=9007199254740993$/);
      await expect(page.getByText("Full decision", { exact: true })).toBeVisible();
    } else {
      await results.filter({ hasText: item }).click();
      await expect(page).toHaveURL(/\/memory\?tab=daily&date=2026-01-02#L4$/);
    }
  }
});

test("an unavailable source can be retried without losing independent results", async ({ page }) => {
  let recovered = false;
  const query = "case-record-990";
  const reference = "mem:328";
  const memory = [{ id: reference, source: "memory", reference, snippet: "Recorded conclusion", tags: [], score: 1 }];
  const conversations = [{ id: 42, scope: "user_webui:42#alpha", snippet: "Status complete", role: "user", time: "" }];
  await page.route("**/api/search/global**", route => route.fulfill({ json: {
    query, memory, logs: [], files: [], conversations, unavailable: recovered ? [] : ["files"],
  } }));
  await page.goto("/webui/");
  await page.getByRole("button", { name: "Command Palette", exact: true }).click();
  const dialog = page.locator(".command-palette");
  await dialog.getByRole("combobox").fill(query);
  await expect(dialog.getByText(/Some sources are unavailable/)).toBeVisible();
  await dialog.getByRole("option", { name: /user_webui:42#alpha/ }).click();
  await expect(dialog).toBeHidden();
  const warning = page.getByText("Temporarily unavailable · Files");
  await expect(warning).toBeVisible();
  const source = page.getByRole("link", { name: reference });
  await expect(source).toHaveAttribute("href", /\/memory\?tab=ltm&memory=328$/);
  await expect(page.getByText("Status complete", { exact: true })).toBeVisible();
  recovered = true;
  await Promise.all([
    page.waitForResponse(response => response.url().includes("/api/search/global")),
    page.getByRole("button", { name: "Retry", exact: true }).click(),
  ]);
  await expect(warning).toHaveCount(0);
  await expect(source).toBeVisible();
});
