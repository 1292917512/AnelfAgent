import { expect, it } from "vitest";
import i18n, { i18nReady } from "@/i18n";
import { registerPluginI18n } from "./plugin-i18n";

it("registers both languages on first use and preserves unloaded core translations", async () => {
  await i18nReady;
  await i18n.changeLanguage("zh");
  registerPluginI18n("channel-example", { zh: { name: "频道" }, en: { name: "Channel" } });
  expect(i18n.t("channel-example:name", { lng: "en" })).toBe("Channel");
  expect(i18n.t("channel-example:name", { lng: "zh" })).toBe("频道");

  registerPluginI18n("config", { zh: { example: "样例" }, en: { example: "Example" } });
  await i18n.changeLanguage("en");
  expect(i18n.t("config:example")).toBe("Example");
  expect(i18n.t("config:searchPlaceholder")).toBe(i18n.getResource("en", "config", "searchPlaceholder"));
});
