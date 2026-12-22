import i18n, { type BackendModule, type ResourceLanguage } from "i18next";
import { initReactI18next } from "react-i18next";
import LanguageDetector from "i18next-browser-languagedetector";
import { loadEntityLocale } from "@/lib/entity-plugin-locales";
import { pageLocales } from "./page-locales";
import zhCommon from "./locales/zh/common.json";
import enCommon from "./locales/en/common.json";

const modules = import.meta.glob<{ default: ResourceLanguage }>(["./locales/*/*.json", "!./locales/*/common.json"]);
const namespaces = new Set(["common"]);
for (const path of Object.keys(modules)) {
  const name = path.split("/").pop()!.slice(0, -5);
  if (!pageLocales.has(name)) namespaces.add(name);
}

/** Vite 资源经 i18next 后端协议加载，语言切换沿用其等待、回退与并发协调。 */
const backend: BackendModule = {
  type: "backend",
  init() {},
  read(language, namespace, callback) {
    const load = async () => {
      const core = await modules[`./locales/${language}/${namespace}.json`]?.();
      if (core) i18n.addResourceBundle(language, namespace, core.default, true, true);
      await loadEntityLocale(language, namespace);
      return i18n.getResourceBundle(language, namespace) ?? {};
    };
    void load().then((bundle) => callback(null, bundle), (error: unknown) => callback(error instanceof Error ? error : new Error(String(error)), false));
  },
};

i18n.on("languageChanged", () => {
  document.documentElement.lang = i18n.resolvedLanguage === "en" ? "en" : "zh-CN";
});

// 并行请求共享 i18next 的错误队列，按调用方依赖的命名空间检查实际可用资源。
function hasLocales(names: Iterable<string>): boolean {
  for (const name of names) {
    if (!i18n.languages?.some((lang) => i18n.hasResourceBundle(lang, name))) return false;
  }
  return true;
}

export const i18nReady = new Promise<void>((resolve, reject) => {
  void i18n.use(LanguageDetector).use(backend).use(initReactI18next).init({
    resources: { zh: { common: zhCommon }, en: { common: enCommon } },
    partialBundledLanguages: true,
    // 生产构建按语言合并文案，允许主语言与回退语言在同一批请求中加载。
    maxParallelReads: (namespaces.size + pageLocales.size) * 2,
    fallbackLng: "zh", supportedLngs: ["zh", "en"], load: "languageOnly",
    defaultNS: "common", ns: [...namespaces],
    interpolation: { escapeValue: false },
    detection: { order: ["localStorage"], caches: ["localStorage"] },
  }, (error: unknown) => { if (error && !hasLocales(namespaces)) reject(error); else resolve(); });
});

/** i18next 的加载 Promise 在请求失败时也会完成。至少有一份当前或回退语言可用再挂载页面。 */
export async function loadViewLocales(names: string[]): Promise<void> {
  if (!names.length) return;
  await i18n.loadNamespaces(names);
  if (!hasLocales(names)) {
    const error = new Error(i18n.t("pageErrorTitle"));
    error.name = "ChunkLoadError";
    throw error;
  }
}

export default i18n;
