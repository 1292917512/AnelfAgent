import { test, expect, openWebChat, closeWebChatOverlay } from "../../../../web/frontend/e2e/fixtures";

const head = { oid: "a".repeat(40), subject: "Local version", timestamp: 1720000000 };
const upstream = { oid: "b".repeat(40), subject: "Improve renderer", timestamp: 1720001000 };
const change = { path: "src/说明 [draft].tsx", index: "M", worktree: "M", special: false };
const patch = { diff: "@@ -1 +1 @@\n-old\n+rendered\n", binary: false, truncated: false, additions: 1, removals: 1 };
const status = { branch: "feature", head, upstream: "team/release", remote: "team", upstream_oid: head.oid,
  ahead: 0, behind: 0, changes: [change] };

test("project Git fetches on demand, shows commit patches and confirms only the reviewed file", async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 360, height: 780 });
  let fetches = 0;
  let restored = false;
  let stale = true;
  let reviews = 0;
  const writes: unknown[] = [];
  const snapshot = () => ({ ...status, ...(fetches ? { upstream_oid: upstream.oid, behind: 1 } : {}),
    changes: restored ? [] : [change] });
  await page.route("**/api/entity/devops/git/status", route => route.fulfill({ json: snapshot() }));
  await page.route("**/api/entity/devops/git/fetch", route => { fetches++; return route.fulfill({ json: snapshot() }); });
  await page.route("**/api/entity/devops/git/history?*", route => route.fulfill({ json: [upstream] }));
  await page.route("**/api/entity/devops/git/commit/files?*", route => route.fulfill({ json: [{ path: "render.ts", status: "M" }] }));
  await page.route("**/api/entity/devops/git/commit/patch?*", route => route.fulfill({ json: patch }));
  await page.route("**/api/entity/devops/git/preview?*", route => {
    expect(new URL(route.request().url()).searchParams.get("path")).toBe(change.path);
    reviews++;
    return route.fulfill({ json: { change, version: String(reviews).repeat(64), head: head.oid, staged: patch, unstaged: patch, targets: ["index", "head"], removes_file: false } });
  });
  await page.route("**/api/entity/devops/git/restore", route => {
    writes.push(route.request().postDataJSON());
    if (stale) { stale = false; return route.fulfill({ status: 409, json: { detail: "changed" } }); }
    restored = true;
    return route.fulfill({ json: { exists: true, refresh_dir: "src" } });
  });
  await page.goto("/webui/");
  await openWebChat(page);
  await closeWebChatOverlay(page);
  await page.getByRole("button", { name: "Workspace tools", exact: true }).click();
  await page.getByRole("button", { name: "Open version control" }).click();
  const dialog = page.getByRole("dialog", { name: "Project Git", exact: true });
  await expect(dialog.getByText("team/release", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Last fetched revision", { exact: false })).toBeVisible();
  expect(fetches).toBe(0);
  await dialog.getByRole("button", { name: "Fetch upstream" }).click();
  await expect(dialog.getByText("Behind 1")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("project-versions.png") });
  await dialog.getByRole("tab", { name: "Compare versions" }).click();
  await dialog.getByRole("button", { name: /Improve renderer/ }).click();
  await dialog.getByRole("button", { name: /render\.ts/ }).click();
  await expect(dialog.getByRole("cell", { name: "+ rendered", exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Back to commit files" }).click();
  await dialog.getByRole("button", { name: "Back to project versions" }).click();
  await dialog.getByRole("tab", { name: "Local changes" }).click();
  await dialog.getByRole("searchbox").fill("说明");
  await dialog.getByRole("button", { name: /说明/ }).click();
  await expect(dialog.getByRole("heading", { name: "Staged changes" })).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "Working tree changes" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("project-file-diff.png") });
  await dialog.getByRole("button", { name: "Restore to current commit" }).click();
  const confirm = page.getByRole("dialog", { name: "Restore the selected file?" });
  await expect(confirm.getByText(change.path, { exact: false })).toBeVisible();
  await confirm.getByRole("button", { name: "Cancel" }).click();
  expect(writes).toEqual([]);
  await dialog.getByRole("button", { name: "Discard unstaged changes only" }).click();
  await confirm.getByRole("button", { name: "Confirm restore" }).click();
  await expect(dialog.getByRole("alert")).toContainText("Review the latest diff");
  await expect(dialog.getByRole("button", { name: "Restore to current commit" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Retry" }).click();
  await dialog.getByRole("button", { name: "Discard unstaged changes only" }).click();
  await confirm.getByRole("button", { name: "Confirm restore" }).click();
  await expect(dialog.getByText(/Working tree clean/)).toBeVisible();
  expect(writes).toEqual([1, 2].map(revision => ({ path: change.path, target: "index", version: String(revision).repeat(64) })));
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("an unsaved project editor blocks a Git restore and keeps the draft", async ({ page }) => {
  const file = { ...change, path: "note.txt" };
  let writes = 0;
  await page.route("**/api/entity/devops/git/status", route => route.fulfill({ json: { ...status, changes: [file] } }));
  await page.route("**/api/entity/devops/git/preview?*", route => route.fulfill({ json: {
    change: file, version: "1".repeat(64), head: head.oid, staged: patch, unstaged: patch, targets: ["index", "head"], removes_file: false,
  } }));
  await page.route("**/api/entity/devops/git/restore", route => { writes++; return route.abort(); });
  await page.goto("/webui/");
  const tree = page.getByRole("button", { name: "Workspace files", exact: true });
  await tree.click();
  await page.getByRole("button", { name: "Project", exact: true }).click();
  await page.getByRole("treeitem").filter({ hasText: "note.txt" }).click();
  const editor = page.locator(".cm-content");
  await expect(editor).toHaveText("project content");
  await editor.click();
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.insertText("Keep this project draft");
  await page.getByRole("button", { name: "Collapse panel (tabs kept)", exact: true }).click();
  await page.getByRole("button", { name: "Workspace tools", exact: true }).click();
  await page.getByRole("button", { name: "Open version control" }).click();
  const dialog = page.getByRole("dialog", { name: "Project Git", exact: true });
  await dialog.getByRole("button", { name: /note\.txt/ }).click();
  await expect(dialog.getByText(/workbench editor has an unsaved draft/)).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Restore to current commit" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("dialog", { name: "Workspace tools", exact: true }).getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Open editor", exact: true }).click();
  await expect(editor).toHaveText("Keep this project draft");
  expect(writes).toBe(0);
});
