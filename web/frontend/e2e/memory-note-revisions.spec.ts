import { test, expect } from "./fixtures";

test("daily note keeps the selected file when an earlier read arrives late", async ({ page }) => {
  const a = "memory/events/2026-01-03.md", b = "memory/events/2026-01-04.md";
  await page.route("**/api/memory/files", route => route.fulfill({
    json: [a, b].map(path => ({ path, lines: "1", size: "1", revision: path })),
  }));
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  let readingA = false;
  let submitted: unknown;
  await page.route("**/api/memory/files/content*", async route => {
    if (route.request().method() === "PUT") {
      submitted = route.request().postDataJSON();
      return route.fulfill({ json: { revision: "saved" } });
    }
    const path = new URL(route.request().url()).searchParams.get("path");
    if (path === a) { readingA = true; await pending; }
    return route.fulfill({ json: { content: path === a ? "first note" : "second note", revision: path } });
  });
  await page.goto("/webui/memory?tab=daily&date=2026-01-03");
  await expect.poll(() => readingA).toBe(true);
  await expect(page.getByRole("button", { name: "Save", exact: true })).toHaveCount(0);
  await page.getByText("2026-01-04", { exact: true }).click();
  const editor = page.getByRole("textbox", { name: b });
  await expect(editor).toHaveValue("second note");
  const late = page.waitForResponse(response => response.url().includes(encodeURIComponent(a)));
  release();
  await late;
  await editor.fill("edited second note");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => submitted).toEqual({ path: b, content: "edited second note", expected_revision: b });
});

test("a note conflict preserves the draft until the user compares the new revision", async ({ page }) => {
  let revision = "first";
  const writes: string[] = [];
  await page.route("**/api/memory/notes", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: { revision, content: revision } });
    writes.push(route.request().postDataJSON().expected_revision);
    if (writes.length === 1) {
      revision = "second";
      return route.fulfill({ status: 409, json: { detail: "File changed" } });
    }
    return route.fulfill({ json: { revision: "third" } });
  });
  await page.goto("/webui/memory?tab=notes");
  const editor = page.getByRole("textbox", { name: "memory/memory.md" });
  await expect(editor).toHaveValue("first");
  await editor.fill("my draft");
  const save = page.getByRole("button", { name: "Save", exact: true });
  await save.click();
  await expect(page.getByText("second", { exact: true })).toBeVisible();
  await expect(page.getByText("File changed", { exact: true })).toHaveCount(0);
  await expect(editor).toHaveValue("my draft");
  await expect(save).toBeDisabled();
  await page.getByRole("button", { name: "Continue editing against this version" }).click();
  await save.click();
  await expect.poll(() => writes).toEqual(["first", "second"]);
});
