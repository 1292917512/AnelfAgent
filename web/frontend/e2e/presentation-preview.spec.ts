import { fileURLToPath } from "node:url";
import { expect, test } from "./fixtures";

for (const extension of ["ppt", "pptx"]) {
  test(`the file tree opens real .${extension} slides and keeps navigation inside the viewer`, async ({ page }, info) => {
    const name = `reading-room.${extension}`;
    const file = fileURLToPath(new URL(`./fixtures/${name}`, import.meta.url));
    await page.route("**/api/workspace/tree?*", route => route.fulfill({ json: { path: "",
      children: [{ path: name, name, type: "file", binary: true, size: 92000, modified: 1 }] } }));
    await page.route("**/api/workspace/file?*", route => route.fulfill({ json: {
      path: name, name, binary: true, content: "", version: "", truncated: false, size: 92000, modified: 1,
    } }));
    let damaged = extension === "pptx";
    await page.route("**/api/workspace/raw?*", route => {
      expect(new URL(route.request().url()).searchParams.get("root")).toBe("workspace");
      return damaged ? route.fulfill({ body: "Incomplete presentation" }) : route.fulfill({ path: file });
    });
    await page.goto("/webui/");
    await page.getByRole("button", { name: "Workspace files", exact: true }).click();
    await page.getByRole("treeitem").filter({ hasText: name }).click();
    const viewer = page.getByRole("region", { name, exact: true });
    if (damaged) {
      await expect(viewer.getByRole("alert")).toContainText("Could not open this presentation");
      damaged = false;
      await viewer.getByRole("button", { name: "Retry" }).click();
    }
    await expect(viewer.getByText("Reading room", { exact: true })).toBeVisible({ timeout: 15000 });
    await expect(viewer.getByRole("button", { name: "Previous slide" })).toBeDisabled();
    await viewer.getByRole("button", { name: "Next slide" }).click();
    await expect(viewer.getByText("Field notes", { exact: true })).toBeVisible();
    await expect(viewer.getByRole("button", { name: "Next slide" })).toBeDisabled();
    await viewer.getByRole("combobox", { name: "Slide zoom" }).selectOption("150");
    await viewer.getByRole("combobox", { name: "Slide zoom" }).selectOption("fit-page");
    await viewer.focus();
    await viewer.press("ArrowLeft");
    await expect(viewer.getByText("Reading room", { exact: true })).toBeVisible();
    await expect(viewer.getByText("Slide 1 of 2")).toBeVisible();
    expect(await viewer.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await page.screenshot({ path: info.outputPath("presentation.png") });
  });
}
