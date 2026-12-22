import { test, expect, openWebChat } from "./fixtures";

test("only current workspace matches can be inserted or sent with Enter", async ({ page }) => {
  const messages: string[] = [];
  let release!: () => void;
  const next = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/chat/send", route => {
    messages.push(route.request().postDataJSON().message);
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/workspace/search?**", async route => {
    const query = new URL(route.request().url()).searchParams.get("q");
    if (query === "new") await next;
    const name = query + ".md";
    return route.fulfill({ json: { query, files: [{ name, path: "docs/" + name, match: "name" }] } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("Use @old");
  await expect(page.getByRole("option", { name: "docs/old.md" })).toBeVisible();
  const requested = page.waitForRequest(request => request.url().includes("/workspace/search?q=new"));
  await input.fill("Use @new");
  await requested;
  try {
    await input.press("Enter");
    await expect(input).toHaveValue("Use @new");
    await expect(page.getByRole("listbox").getByRole("option")).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByRole("option", { name: "docs/new.md" })).toBeVisible();
  await input.press("Enter");
  await expect(input).toHaveValue("Use [new.md](./docs/new.md)");
  expect(messages).toEqual([]);
});

test("file suggestions stay readable and follow keyboard selection inside the chat pane", async ({ page }, testInfo) => {
  const files = Array.from({ length: 24 }, (_, index) => ({
    name: index + ".md", path: "docs/" + index + ".md", match: "name",
  }));
  await page.route("**/api/workspace/search?**", route => route.fulfill({ json: { query: "docs", files } }));
  await page.goto("/webui/");
  await openWebChat(page);
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("Check @docs");
  const list = page.getByRole("listbox");
  await expect(list.getByRole("option")).toHaveCount(files.length);
  await input.press("ArrowUp");
  const selected = list.getByRole("option", { selected: true });
  await expect(selected).toHaveText("docs/23.md");
  await expect(selected).toBeInViewport({ ratio: 0.9 });
  await expect(input).toHaveAttribute("aria-activedescendant", await selected.getAttribute("id") ?? "missing");
  for (const theme of ["light", "dark"]) {
    await page.evaluate(value => {
      document.documentElement.dataset.theme = value;
      document.documentElement.classList.toggle("dark", value === "dark");
    }, theme);
    await expect(list).toHaveCSS("background-color", /^rgb\(/);
    await expect(page.locator(".composer-card")).toHaveCSS("background-color",
      await list.evaluate(node => getComputedStyle(node).backgroundColor));
    await expect(list).toBeInViewport({ ratio: 0.98 });
    await page.screenshot({ path: testInfo.outputPath("mentions-" + theme + ".png") });
  }
  await input.press("Tab");
  await expect(input).toHaveValue("Check [23.md](./docs/23.md)");
  await expect(list).toHaveCount(0);
});

test("IME confirmation leaves the draft intact and a pointer picks only the intended file", async ({ page, isMobile }) => {
  const file = { name: "预算 (2).md", path: "docs/预算 (2).md", match: "name" };
  await page.route("**/api/workspace/search?**", route => route.fulfill({ json: { query: "预算", files: [file] } }));
  await page.goto("/webui/");
  await openWebChat(page);
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("核对 @预算 的金额");
  for (let i = 0; i < " 的金额".length; i++) await input.press("ArrowLeft");
  const option = page.getByRole("option", { name: file.path });
  await expect(option).toBeVisible();
  await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await expect(input).toHaveValue("核对 @预算 的金额");
  if (isMobile) await option.tap();
  else await option.click();
  await expect(input).toHaveValue("核对 [预算 (2).md](./docs/%E9%A2%84%E7%AE%97%20%282%29.md) 的金额");
  await expect(input).toBeFocused();
});

test("bare mentions do not query an empty term and Escape dismisses unavailable suggestions", async ({ page }) => {
  const queries: string[] = [];
  await page.route("**/api/workspace/search?**", route => {
    queries.push(new URL(route.request().url()).searchParams.get("q") ?? "");
    return route.fulfill({ status: 503, json: { detail: "Search unavailable" } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("hello@example.org");
  await expect(page.getByRole("listbox")).toHaveCount(0);
  await input.fill("@");
  await expect(page.getByRole("listbox")).toContainText("Type a file name");
  await input.press("Escape");
  await expect(page.getByRole("listbox")).toHaveCount(0);
  await input.fill("@missing");
  await expect(page.getByRole("listbox")).toContainText("Search unavailable");
  await input.press("Escape");
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("@missing");
  await expect(page.getByRole("listbox")).toHaveCount(0);
  expect(queries).toEqual(["missing"]);
});
