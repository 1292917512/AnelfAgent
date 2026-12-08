import type { ChannelPlugin } from "@/lib/channel-plugins";
import { registerPluginI18n } from "@/lib/plugin-i18n";

registerPluginI18n("config", {
  zh: { sections: { "adapter/wecombot": "企业微信智能机器人" } },
  en: { sections: { "adapter/wecombot": "WeCom smart bot" } },
});

export default {} satisfies ChannelPlugin;
