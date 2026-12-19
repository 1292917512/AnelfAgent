/**
 * 插件 i18n 注册 — 模块前端（channels/<id>/frontend、entities/<name>/panel）
 * 自带 locales/{zh,en}.json，模块加载时经本函数自注册。
 *
 * 命名空间约定：频道插件用 `channel-<id>`；实体面板沿用原命名空间名（如 "ssh"）。
 * 覆盖语义：deep 合并 + overwrite，插件包与核心 locale 同名键以插件为准。
 */
import i18n from "i18next";

export interface PluginLocales {
  zh: Record<string, unknown>;
  en: Record<string, unknown>;
}

export function registerPluginI18n(ns: string, locales: PluginLocales): void {
  // addResourceBundle 会注册命名空间，两种语言必须使用写入前的同一个判断。
  const extendsNamespace = i18n.options.ns?.includes(ns);
  for (const language of ["zh", "en"] as const) {
    const merge = () => {
      i18n.addResourceBundle(language, ns, locales[language], true, true);
    };
    if (!extendsNamespace || i18n.hasResourceBundle(language, ns)) {
      merge();
      continue;
    }
    // 提前写入部分字段会让 i18next 跳过该语言整份核心文案。
    const afterLoad = () => {
      if (!i18n.hasResourceBundle(language, ns)) return;
      i18n.off("languageChanged", afterLoad);
      merge();
    };
    i18n.on("languageChanged", afterLoad);
  }
}
