import { test, expect } from "./fixtures";

test("config search keeps IME preedit intact and publishes only confirmed text", async ({ page, context }) => {
  await page.route("**/api/config/meta", route => route.fulfill({ json: { groups: [{ group: "mind/core", items: [
    { key: "confirm", title: "是否再要确认", type: "boolean", description: "", value: false, default: false, editable: true },
    { key: "proxy", title: "代理设置", type: "boolean", description: "", value: false, default: false, editable: true },
  ] }] } }));
  await page.goto("/webui/config?group=mind%2Fcore&ref=ime");
  const input = page.getByRole("textbox", { name: "Search config (key / description)", exact: true });
  const otherSetting = page.getByRole("switch", { name: "代理设置", exact: true });
  await expect(otherSetting).toBeVisible();
  await input.focus();
  const ime = await context.newCDPSession(page);
  const compose = (text: string) => ime.send("Input.imeSetComposition", { text, selectionStart: text.length, selectionEnd: text.length });
  const query = () => new URL(page.url()).searchParams.get("q");

  for (const preedit of ["z", "za", "zai", "zai'y", "zai'ya", "zai'yao"]) {
    await compose(preedit);
    await expect(input).toHaveValue(preedit);
    expect(query()).toBeNull();
  }
  await expect(otherSetting).toBeVisible();
  await ime.send("Input.insertText", { text: "再要" });
  await expect(input).toHaveValue("再要");
  await expect.poll(query).toBe("再要");
  await expect(otherSetting).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "是否再要确认", exact: true })).toBeVisible();

  for (const preedit of ["q", "qu", "que", "qu", ""]) {
    await compose(preedit);
    await expect(input).toHaveValue("再要" + preedit);
    expect(query()).toBe("再要");
  }
  await input.press("Home");
  await input.press("ArrowRight");
  await input.pressSequentially("ab");
  await input.press("Backspace");
  await expect(input).toHaveValue("再a要");
  await expect.poll(query).toBe("再a要");
  await input.press("Shift+ArrowLeft");
  await compose("xu");
  await expect(input).toHaveValue("再xu要");
  expect(query()).toBe("再a要");
  await ime.send("Input.insertText", { text: "需" });
  await expect.poll(query).toBe("再需要");
  await page.reload();
  await expect(input).toHaveValue("再需要");
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(input).toHaveValue("");
  await expect(input).toBeFocused();
  await expect(page).toHaveURL(/\/config\?group=mind%2Fcore&ref=ime$/);
});

test("group search pages the full catalog and filters explicit settings without indexing values", async ({ page }) => {
  const items = Array.from({ length: 61 }, (_, index) => ({
    key: "test_" + index, title: "Limit " + index, description: "Maximum entries", type: "integer", value: 79123,
    default: 79123, editable: true, value_source: index === 60 ? "environment" : index === 1 ? "configured" : "default",
  }));
  let reads = 0;
  await page.route("**/api/config/meta", route => {
    reads++;
    return route.fulfill({ json: { groups: [{ group: "mind/core", items }] } });
  });
  await page.route("**/api/config/meta/test_30", route => {
    const field = items[30]!;
    field.value = Math.min(route.request().postDataJSON().value, 80000);
    field.value_source = "configured";
    return route.fulfill({ json: { status: "ok", key: field.key, value: field.value, updates: [field] } });
  });
  await page.goto("/webui/config?q=core%20limit");
  const rows = page.locator(".config-item");
  await expect(rows).toHaveCount(30);
  await expect(page.getByText("1 group", { exact: true })).toBeVisible();
  await expect(page.getByText("61 matches")).toBeVisible();
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(rows.first()).toContainText("Limit 30");
  const number = rows.first().getByRole("spinbutton");
  await number.fill("81000");
  await number.press("Enter");
  await expect(number).toHaveValue("80000");
  await page.getByRole("button", { name: "Configured (3)" }).click();
  await expect(rows).toHaveCount(3);
  expect(reads).toBe(1);
  await expect(rows.last()).toContainText("Limit 60");
  await page.reload();
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(1).getByRole("spinbutton")).toHaveValue("80000");
  await page.getByRole("textbox", { name: /Search config/ }).fill("79123");
  await expect(rows).toHaveCount(0);
  await expect(page.getByText("No matching config items")).toBeVisible();
});
