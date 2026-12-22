import { useDialogSession } from "@/hooks/useDialogSession";
import { useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ConfigLink } from "@/components/common/ConfigLink";
import { Plus, Trash2 } from "lucide-react";
import type { DecisionModel, DecisionProvider, JudgmentProtocol } from "@/lib/types";
import { judgmentApi } from "@/lib/api";
import { Button, Input, Modal, ConfirmDialog, Select } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";

interface Props { id?: string; provider?: DecisionProvider; onClose: () => void }

export function JudgmentProviderEditor({ id = "", provider, onClose }: Props) {
  const session = useDialogSession(onClose);
  const { t } = useTranslation(["models", "common"]);
  const cache = useQueryClient();
  const [providerId, setProviderId] = useState(id);
  const [name, setName] = useState(provider?.name ?? "");
  const [url, setUrl] = useState(provider?.base_url ?? "");
  const [protocol, setProtocol] = useState<JudgmentProtocol>(provider?.protocol ?? "typesafe");
  const [key, setKey] = useState(provider?.api_key ?? "");
  const [useProxy, setUseProxy] = useState(provider?.use_proxy ?? false);
  const nextRow = useRef(Object.keys(provider?.models ?? {}).length);
  const [models, setModels] = useState(() => Object.entries(provider?.models ?? {}).map(([mid, model], row) => ({ row, id: mid, ...model })));
  const ids = models.map((model) => model.id.trim());
  const duplicate = new Set(ids).size !== ids.length;
  const valid = providerId.trim() && name.trim() && url.trim() && !duplicate && models.every((model) => model.id.trim() && model.model.trim());
  const updateModel = (row: number, change: Partial<DecisionModel & { id: string }>) =>
    setModels((current) => current.map((entry) => entry.row === row ? { ...entry, ...change } : entry));
  const payload: DecisionProvider = { name, protocol, base_url: url, api_key: key, use_proxy: useProxy,
    models: Object.fromEntries(models.map((entry) => [entry.id.trim(), {
      name: entry.name, model: entry.model, supports_vision: !!entry.supports_vision,
      supports_box: protocol === "typesafe" && !!entry.supports_vision && !!entry.supports_box,
    }])) };
  const save = useMutation({
    mutationFn: () => judgmentApi.saveProvider(providerId.trim(), payload),
    onSuccess: async () => { await cache.invalidateQueries({ queryKey: ["judgmentCatalog"] }); session.close(); },
  });
  const dirty = providerId !== id || name !== (provider?.name ?? "") || url !== (provider?.base_url ?? "")
    || key !== (provider?.api_key ?? "") || useProxy !== (provider?.use_proxy ?? false) || protocol !== (provider?.protocol ?? "typesafe")
    || models.length !== Object.keys(provider?.models ?? {}).length
    || models.some((model) => {
      const saved = provider?.models[model.id];
      return saved?.name !== model.name || saved?.model !== model.model
        || !!saved?.supports_vision !== !!model.supports_vision || !!saved?.supports_box !== !!model.supports_box;
    });
  const guard = useDiscardChanges(dirty, session.close, save.isPending);
  return <>
    <Modal {...session.surfaceProps} onClose={guard.requestClose} title={t(id ? "judgment.editProvider" : "judgment.addProvider")} width="max-w-2xl" dismissible={!save.isPending} footer={<>
      <Button onClick={guard.requestClose} disabled={save.isPending}>{t("common:cancel")}</Button>
      <Button variant="primary" disabled={!valid} loading={save.isPending} onClick={() => save.mutate()}>{t("common:save")}</Button>
    </>}>
      <fieldset disabled={save.isPending} className="space-y-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <label className="space-y-1.5 text-xs text-muted">{t("judgment.providerId")}<Input value={providerId} disabled={!!id} onChange={(e) => setProviderId(e.target.value)} /></label>
          <label className="space-y-1.5 text-xs text-muted">{t("judgment.providerName")}<Input value={name} onChange={(e) => setName(e.target.value)} /></label>
        </div>
        <label className="block space-y-1.5 text-xs text-muted">{t("judgment.protocol")}<Select className="w-full" aria-label={t("judgment.protocol")} value={protocol}
          onChange={(e) => setProtocol(e.target.value === "aliyun" ? "aliyun" : "typesafe")}>
          <option value="typesafe">{t("judgment.protocols.typesafe")}</option><option value="aliyun">{t("judgment.protocols.aliyun")}</option>
        </Select></label>
        <label className="block space-y-1.5 text-xs text-muted">{t("judgment.serviceUrl")}<Input placeholder={protocol === "aliyun" ? "https://…/compatible-mode/v1" : "https://api.typesafe.ai"} value={url} onChange={(e) => setUrl(e.target.value)} /></label>
        <div className="space-y-2 rounded-xl border border-border bg-elevated p-3">
          <label className="flex min-h-9 cursor-pointer items-center gap-2.5 text-sm text-heading">
            <input type="checkbox" className="accent-accent" checked={useProxy} onChange={(event) => setUseProxy(event.target.checked)} />
            {t("judgment.useProxy")}
          </label>
          <p className="text-xs leading-relaxed text-muted">{t("judgment.proxyHint")}</p>
          <ConfigLink config={{ group: "network/proxy" }} target="_blank" rel="noopener noreferrer" className="min-h-9">{t("judgment.proxySettings")}</ConfigLink>
        </div>
        <label className="block space-y-1.5 text-xs text-muted">{t("judgment.apiKey")}<Input type="password" autoComplete="new-password" value={key} onChange={(e) => setKey(e.target.value)} /></label>
        <p className="text-xs text-muted">{t("judgment.keyHint")}</p>
        <div className="flex items-center justify-between gap-3"><h3 className="text-sm font-medium">{t("judgment.models")}</h3><Button size="sm" disabled={models.length >= 64} onClick={() => setModels([...models, { row: nextRow.current++, id: "", name: "", model: "" }])}><Plus size={14} />{t("judgment.addModel")}</Button></div>
        <div className="space-y-3">
          {models.map((model, index) => <div key={model.row} className="rounded-xl border border-border p-3 space-y-3">
            <div className="flex items-center justify-between"><span className="text-xs text-muted">{t("judgment.modelNumber", { count: index + 1 })}</span><Button size="icon" variant="ghost" aria-label={t("judgment.removeModel", { name: model.name || model.id || index + 1 })} onClick={() => setModels(models.filter((entry) => entry.row !== model.row))}><Trash2 size={14} /></Button></div>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-xs text-muted">{t("judgment.modelId")}<Input value={model.id} onChange={(e) => updateModel(model.row, { id: e.target.value })} /></label>
              <label className="space-y-1 text-xs text-muted">{t("judgment.modelName")}<Input value={model.name} onChange={(e) => updateModel(model.row, { name: e.target.value })} /></label>
            </div>
            <label className="block space-y-1 text-xs text-muted">{t("judgment.apiModel")}<Input placeholder={protocol === "aliyun" ? "decision-model" : "jev-latest"} value={model.model} onChange={(e) => updateModel(model.row, { model: e.target.value })} /></label>
            <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
              <label className="flex min-h-9 items-center gap-2"><input type="checkbox" className="accent-accent" checked={!!model.supports_vision}
                onChange={(e) => updateModel(model.row, { supports_vision: e.target.checked, supports_box: e.target.checked && !!model.supports_box })} />{t("judgment.vision")}</label>
              {protocol === "typesafe" && <label className="flex min-h-9 items-center gap-2"><input type="checkbox" className="accent-accent" disabled={!model.supports_vision}
                checked={!!model.supports_box} onChange={(e) => updateModel(model.row, { supports_box: e.target.checked })} />{t("judgment.box")}</label>}
            </div>
          </div>)}
          {duplicate && <p role="alert" className="text-sm text-danger">{t("judgment.duplicateId")}</p>}
        </div>
        <p className="text-xs text-muted">{t("judgment.defaultRemovalHint")}</p>
      </fieldset>
      {save.error && <div className="mt-3"><QueryError compact error={save.error} /></div>}
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
  </>;
}
