import { test, expect } from "./fixtures";

test("a late save only settles the submitted memory draft and its actual revision", async ({ page }) => {
  const record = { id: 7, version: 3, content: "Original", importance: 0.5, tags: [], memory_type: "semantic" };
  const writes: { content: string; expected_version: number }[] = [];
  let release!: () => void;
  const blocked = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/memory/**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/paginated")) return route.fulfill({ json: { items: [{ ...record, type: "semantic" }], pages: 1, total: 1 } });
    if (url.pathname.endsWith("/7")) {
      if (route.request().method() === "GET") return route.fulfill({ json: record });
      const write = route.request().postDataJSON();
      writes.push(write);
      if (writes.length === 1) await blocked;
      if (write.content !== record.content) record.version++;
      record.content = write.content;
      return route.fulfill({ json: { ok: true, version: record.version } });
    }
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto("/webui/memory?tab=ltm");
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const editor = page.getByRole("textbox", { name: "Memory content" });
  const save = page.getByRole("button", { name: "Save", exact: true });
  await editor.fill("First revision");
  await save.click();
  await expect.poll(() => writes.length).toBe(1);
  try {
    await editor.fill("Second revision");
  } finally {
    release();
  }
  await expect(save).toBeEnabled();
  await expect(editor).toHaveValue("Second revision");
  await save.click();
  await expect(editor).toHaveCount(0);
  expect(writes).toMatchObject([
    { content: "First revision", expected_version: 3 },
    { content: "Second revision", expected_version: 4 },
  ]);
});

test("reviewing concurrent AI edits keeps local changes and adopts untouched fields", async ({ page }, info) => {
  const first = { id: 7, version: 2, content: "First fact", importance: 0.5, tags: [], memory_type: "semantic" };
  const second = { ...first, id: 8, content: "Second fact" };
  const writes: unknown[] = [];
  await page.route("**/api/memory/**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/paginated")) return route.fulfill({ json: {
      items: [first, second].map(item => ({ ...item, type: item.memory_type })), pages: 1, total: 2,
    } });
    if (url.pathname.endsWith("/8")) return route.fulfill({ json: second });
    if (url.pathname.endsWith("/7")) {
      if (route.request().method() === "GET") return route.fulfill({ json: first });
      writes.push(route.request().postDataJSON());
      if (writes.length === 1) {
        Object.assign(first, { version: 3, content: "AI correction", importance: 0.9 });
        return route.fulfill({ status: 409, json: { detail: "Version conflict" } });
      }
      return route.fulfill({ json: { ok: true, version: 4 } });
    }
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto("/webui/memory?tab=ltm");
  const articles = page.getByRole("article");
  const row = (id: number) => articles.filter({ has: page.getByText("#" + id, { exact: true }) });
  const editor = (id: number) => row(id).getByRole("textbox", { name: "Memory content" });
  await row(7).getByRole("button", { name: "Edit", exact: true }).click();
  await editor(7).fill("My update");
  await row(8).getByRole("button", { name: "Edit", exact: true }).click();
  await editor(8).fill("Other draft");
  await expect(editor(7)).toHaveValue("My update");
  const save = row(7).getByRole("button", { name: "Save", exact: true });
  await save.click();
  await expect(row(7).getByText("AI correction", { exact: true })).toBeVisible();
  await expect(save).toBeDisabled();
  await expect(editor(7)).toHaveValue("My update");
  expect(await row(7).evaluate(row => row.scrollWidth <= row.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("review-draft.png") });
  await row(7).getByRole("button", { name: "Keep my changes on version 3" }).click();
  await save.click();
  await expect(editor(7)).toHaveCount(0);
  await expect(editor(8)).toHaveValue("Other draft");
  expect(writes).toMatchObject([
    { content: "My update", importance: 0.5, expected_version: 2 },
    { content: "My update", importance: 0.9, expected_version: 3 },
  ]);
});

test("profile edits made during save retain the returned revision", async ({ page }) => {
  const profile = { scope_type: "agent", scope_id: "self", personality: "Before", revision: "r1" };
  const revisions: string[] = [];
  let release!: () => void;
  const blocked = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/memory/entities**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/aliases")) return route.fulfill({ json: [] });
    if (path.endsWith("/timeline")) return route.fulfill({ json: { items: [] } });
    if (route.request().method() === "PUT") {
      const { revision, personality } = route.request().postDataJSON();
      revisions.push(revision);
      if (revisions.length === 1) await blocked;
      profile.personality = personality;
      profile.revision = "r" + (revisions.length + 1);
      return route.fulfill({ json: { revision: profile.revision, synced: true, changed: true } });
    }
    return route.fulfill({ json: [profile] });
  });
  await page.goto("/webui/memory?tab=entity");
  await page.getByRole("button", { name: /self \(agent\)/ }).click();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const editor = page.getByRole("textbox", { name: "Entity Profiles", exact: true });
  const save = page.getByRole("button", { name: "Save", exact: true });
  await editor.fill("Submitted text");
  await save.click();
  await expect.poll(() => revisions.length).toBe(1);
  try {
    await editor.fill("More detail");
  } finally {
    release();
  }
  await expect(save).toBeEnabled();
  await expect(editor).toHaveValue("More detail");
  await save.click();
  await expect(editor).toHaveCount(0);
  expect(revisions).toEqual(["r1", "r2"]);
});

test("failed memory creation leaves the form intact for a retry", async ({ page }) => {
  let attempts = 0;
  await page.route("**/api/memory/**", route => {
    if (route.request().method() === "POST") {
      attempts++;
      expect(route.request().postDataJSON().content).toBe("Keep me");
      if (attempts === 1) return route.fulfill({ status: 503, json: { detail: "Store unavailable" } });
      return route.fulfill({ json: { id: 12 } });
    }
    return route.fulfill({ json: { items: [], total: 0, pages: 1 } });
  });
  await page.goto("/webui/memory?tab=ltm");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  const editor = page.getByPlaceholder("Memory content...");
  const create = page.locator("fieldset").getByRole("button", { name: "Create", exact: true });
  await editor.fill("Keep me");
  await create.click();
  await expect(page.getByText("Store unavailable")).toBeVisible();
  await expect(editor).toHaveValue("Keep me");
  await create.click();
  await expect(editor).toHaveCount(0);
  expect(attempts).toBe(2);
});
