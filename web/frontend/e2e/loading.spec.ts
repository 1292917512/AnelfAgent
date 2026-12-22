import { test, expect } from "./fixtures";

test("sign-in and the workspace do not preload inactive pages or channel plugins", async ({ page }) => {
  const scripts: string[] = [];
  page.on("request", (request) => {
    if (request.resourceType() === "script") scripts.push(new URL(request.url()).pathname);
  });
  await page.route("**/api/auth/check", (route) => route.fulfill({ json: { required: true, authenticated: false } }));
  await page.route("**/api/auth/login", (route) => route.fulfill({ json: {} }));
  await page.goto("/webui/");
  const password = page.getByPlaceholder("Enter access password");
  await expect(password).toBeVisible();
  expect(scripts.some((url) => /\/(?:Chat-[^/]+\.js|Chat\.tsx)$/.test(url))).toBe(false);
  await password.fill("test");
  await page.getByRole("button", { name: "Sign In" }).click();
  await expect(page.locator(".activity-empty")).toBeVisible();
  expect(scripts.some((url) => /\/(?:pages-(?:memory|capabilities|management)|channel-manifests)-/.test(url))).toBe(false);
});

test("missing page translations fall back or offer a working refresh", async ({ page }) => {
  await page.addInitScript(() => sessionStorage.setItem("anelf:chunk-reload-at", String(Date.now())));
  const english = /\/(?:assets\/pages-memory-en-[^/]+\.js|locales\/en\/memory\.json)(?:\?.*)?$/;
  const chinese = /\/(?:assets\/pages-memory-zh-[^/]+\.js|locales\/zh\/memory\.json)(?:\?.*)?$/;
  await page.route(english, (route) => route.abort());
  await page.goto("/webui/memory");
  await expect(page.getByRole("tab", { name: "总览", exact: true })).toBeVisible();
  await page.route(chinese, (route) => route.abort());
  await page.reload();
  const alert = page.getByRole("alert").filter({ hasText: "Failed to load page" });
  await expect(alert).toBeVisible();
  await expect(page.getByText("tabs.overview", { exact: true })).toHaveCount(0);
  await page.unroute(english);
  await page.unroute(chinese);
  await alert.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Overview", exact: true })).toBeVisible();
});

test("dialogs use short motion without animating layout and respect reduced motion", async ({ page }) => {
  await page.goto("/webui/tasks");
  const edit = page.getByRole("button", { name: "Edit", exact: true });
  await expect(edit).not.toHaveCSS("transition-property", "all");
  await edit.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  const duration = await dialog.evaluate((element) => Number.parseFloat(getComputedStyle(element).animationDuration));
  expect(duration).toBeLessThanOrEqual(0.2);
  await expect(page.locator(".dialog-overlay")).toHaveCSS("backdrop-filter", "none");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(edit).toBeFocused();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await edit.click();
  await expect(dialog).toHaveCSS("animation-name", "none");
  const bounds = await dialog.boundingBox();
  expect(bounds).not.toBeNull();
  expect(bounds!.y).toBeGreaterThanOrEqual(0);
  expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(page.viewportSize()!.height + 1);
});

for (const route of ["models", "memory", "data", "thinking"]) {
  test(`${route} opens without downloading inactive editors or graphs`, async ({ page }, testInfo) => {
    const scripts: string[] = [];
    page.on("request", (request) => {
      if (request.resourceType() === "script") scripts.push(new URL(request.url()).pathname);
    });
    await page.goto(`/webui/${route}`);
    await expect(page.locator("#main-content")).toBeVisible();
    await expect(page.getByRole("status", { name: "Loading...", exact: true })).toHaveCount(0);
    const assets = scripts.filter((path) => path.startsWith("/webui/assets/"));
    if (assets.length) expect(assets.length).toBeLessThanOrEqual(35);
    expect(scripts.some((path) => /(?:CogneePanel|GraphPanel|FlowView|QueryPanel|RowEditModal|RowDetailModal|FileEditor|RecallPolicyPanel|ConvPanel|PptxPreview)[-.]/.test(path))).toBe(false);
    await testInfo.attach("initial-scripts", { body: JSON.stringify(scripts, null, 2), contentType: "application/json" });
    if (route === "memory") {
      await page.getByRole("tab", { name: "Automatic recall", exact: true }).click();
      await expect(page.getByRole("group", { name: "Automatic recall", exact: true })).toBeVisible();
      await expect(page.getByRole("switch", { name: "Background enrichment", exact: true })).toBeVisible();
    }
  });
}

test("a slow graph download keeps page tabs usable and loads on demand", async ({ page }) => {
  await page.route("**/api/memory/graph**", (route) => route.fulfill({ json: { nodes: [], edges: [], stats: { nodes: 0, edges: 0, node_types: {}, top_predicates: {} } } }));
  let release = () => {};
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let requested = false;
  await page.route(/\/(?:assets\/GraphPanel-[^/]+\.js|src\/pages\/memory\/graph\/GraphPanel\.tsx)(?:\?.*)?$/, async (route) => {
    requested = true;
    await gate;
    await route.continue();
  });
  try {
    await page.goto("/webui/memory");
    await expect(page.getByRole("tab", { name: "Overview", exact: true })).toBeVisible();
    expect(requested).toBe(false);
    await page.getByRole("tab", { name: "Graph", exact: true }).click();
    await expect.poll(() => requested).toBe(true);
    await expect(page.getByRole("status", { name: "Loading...", exact: true })).toBeVisible();
    await page.getByRole("tab", { name: "Overview", exact: true }).click();
    await expect(page.getByRole("tab", { name: "Overview", exact: true })).toHaveAttribute("aria-selected", "true");
    release();
    await page.getByRole("tab", { name: "Graph", exact: true }).click();
    await expect(page.getByRole("button", { name: "Add relation", exact: true })).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
  } finally { release(); }
});
