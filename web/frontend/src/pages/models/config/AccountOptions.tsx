import { useTranslation } from "react-i18next";
import { Select, Switch } from "@/components/ui";
import type { AccountProvider } from "@/lib/types";
import { parseJsonObject } from "./model-editor-data";
import type { ModelEditorState } from "./useModelEditor";

export function AccountOptions({ spec, editor }: { spec: AccountProvider; editor: ModelEditorState }) {
  const { t } = useTranslation("models");
  const { features } = spec;
  const { jsonDrafts, setJsonDrafts, setJsonEnabled, builtinToolsText, setBuiltinToolsText } = editor;
  const extra = parseJsonObject(jsonDrafts.extra_body);
  const setOption = (key: string, value: string) => {
    const updated = { ...extra };
    if (value) updated[key] = value;
    else delete updated[key];
    setJsonEnabled(prev => ({ ...prev, extra_body: !!Object.keys(updated).length }));
    setJsonDrafts(prev => ({ ...prev, extra_body: JSON.stringify(updated, null, 2) }));
  };
  return <section className="space-y-3 border-t border-border pt-4 text-sm">
    <h3 className="font-semibold">{t("account.options", { title: spec.title })}</h3>
    {features.includes("verbosity") && <label className="flex items-center justify-between gap-3">
      {t("account.verbosity")}
      <Select value={String(extra.verbosity ?? "")} onChange={event => setOption("verbosity", event.target.value)}>
        <option value="">{t("effortProviderDefault")}</option>
        <option value="low">{t("account.brief")}</option>
        <option value="medium">{t("account.normal")}</option>
        <option value="high">{t("account.detailed")}</option>
      </Select>
    </label>}
    {features.includes("summary") && editor.draft.supports_reasoning && <div className="flex items-center justify-between gap-3">
      {t("account.summary")}<Switch label={t("account.summary")} checked={extra.summary === "auto"}
        onChange={on => setOption("summary", on ? "auto" : "")} /></div>}
    {features.includes("web_search") && <div className="flex items-center justify-between gap-3">
      {t("account.web")}<Switch label={t("account.web")} checked={builtinToolsText.includes("web_search")}
        onChange={on => setBuiltinToolsText(on ? "web_search" : "")} /></div>}
    <p className="text-xs leading-relaxed text-muted">{t("account.limits")}</p>
  </section>;
}
