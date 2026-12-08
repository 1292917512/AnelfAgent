import type { ChannelPlugin } from "@/lib/channel-plugins";
import { registerPluginI18n } from "@/lib/plugin-i18n";
import zh from "./locales/zh.json";
import en from "./locales/en.json";

registerPluginI18n("channel-wecom", { zh, en });
registerPluginI18n("config", {
  zh: { sections: { "adapter/wecom": "企业微信个人号" } },
  en: { sections: { "adapter/wecom": "WeCom personal account" } },
});

export default {
  settings: () => import("./SetupPanel"),
} satisfies ChannelPlugin;
