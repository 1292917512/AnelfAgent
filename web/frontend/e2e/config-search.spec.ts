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
