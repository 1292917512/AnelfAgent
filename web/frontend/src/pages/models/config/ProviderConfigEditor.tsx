import { useDialogSession } from "@/hooks/useDialogSession";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Pencil, Save, TestTube } from "lucide-react";
import type { ProviderConfig, UpdateProviderConfig } from "@/lib/types";
import { modelsApi, providersApi } from "@/lib/api";
import { Button, ConfirmDialog, Modal, Switch } from "@/components/ui";
import { useRefreshModels } from "@/lib/model-queries";
import { QueryError } from "@/components/common/AsyncState";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";
import { ProviderFields, providerFields, type ProviderFieldsValue } from "./ProviderFields";

function ProviderEditor({ provider, onClose }: { provider: ProviderConfig; onClose: () => void }) {
  const session = useDialogSession(onClose);
  const { t } = useTranslation(["models", "common"]);
  const client = useQueryClient();
  const refresh = useRefreshModels();
  const [initial] = useState(() => providerFields(provider));
  const [draft, setDraft] = useState<ProviderFieldsValue>(initial);
  const [clearKey, setClearKey] = useState(false);
  const dirty = clearKey || JSON.stringify(draft) !== JSON.stringify(initial);
  const save = useMutation({
    mutationFn: (data: UpdateProviderConfig) => providersApi.update(provider.id, data),
    onSuccess: async () => {
      client.removeQueries({ queryKey: ["remoteModels", provider.id] });
      await Promise.all([client.invalidateQueries({ queryKey: ["providers"] }), refresh()]);
      session.close();
    },
  });
  const test = useMutation({ mutationFn: () => modelsApi.test(draft.base_url, clearKey ? "" : draft.api_key,
    clearKey ? "" : provider.id, draft.api_type, draft.proxy_mode).then((response) => response.data.result) });
  const change = (next: ProviderFieldsValue) => {
    test.reset();
    save.reset();
    setDraft(next);
  };
  const busy = save.isPending || test.isPending;
  const guard = useDiscardChanges(dirty, session.close, busy);
  return <>
    <Modal {...session.surfaceProps} onClose={guard.requestClose} title={t("providerConfig")} width="max-w-2xl" dismissible={!busy} footer={<>
      <Button onClick={guard.requestClose} disabled={busy}>{t("common:cancel")}</Button>
      {!provider.account && <Button loading={test.isPending} disabled={save.isPending} onClick={() => test.mutate()}><TestTube size={14} />{t("common:test")}</Button>}
      <Button variant="primary" loading={save.isPending} disabled={!dirty || test.isPending}
        onClick={() => save.mutate(clearKey ? { ...draft, api_key: "", clear_api_key: true } : draft)}><Save size={14} />{t("common:save")}</Button>
    </>}>
      <fieldset disabled={busy}>
        <ProviderFields value={draft} onChange={change} managed={!!provider.account} clearKey={clearKey} />
        {!provider.account && initial.api_key && <div className="mt-3 flex items-center justify-between gap-4 rounded-lg bg-secondary p-3">
          <div className="space-y-1">
            <p className="text-sm font-medium">{t("clearProviderKey")}</p>
            <p className="text-xs leading-relaxed text-muted">{t(clearKey ? "removeKeyHint" : "keepKeyHint")}</p>
          </div>
          <Switch checked={clearKey} label={t("clearProviderKey")} onChange={next => {
            test.reset();
            save.reset();
            setClearKey(next);
          }} />
        </div>}
      </fieldset>
      {test.data && <p role="status" className="mt-4 break-words rounded-lg border border-border bg-elevated p-3 text-sm">{test.data}</p>}
      {(save.error || test.error) && <div className="mt-4"><QueryError compact error={save.error || test.error} /></div>}
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
  </>;
}

export function ProviderConfigEditor({ provider }: { provider: ProviderConfig }) {
  const { t } = useTranslation(["models", "common"]);
  const [editing, setEditing] = useState(false);
  const client = useQueryClient();
  const refresh = useRefreshModels();
  const toggle = useMutation({
    mutationFn: (enabled: boolean) => providersApi.update(provider.id, { provider_enabled: enabled }),
    retry: false,
    onSettled: () => Promise.all([client.invalidateQueries({ queryKey: ["providers"] }), refresh()]),
  });
  return <section className="rounded-lg border border-border bg-elevated p-4">
    <div className="flex items-center justify-between gap-3">
      <h4 className="text-sm font-medium text-heading">{t("providerConfig")}</h4>
      <Button size="sm" onClick={() => setEditing(true)}><Pencil size={13} />{t("common:edit")}</Button>
    </div>
    {!provider.account && <div className="mt-3 flex items-center justify-between gap-3">
      <div>
        <p className="text-sm font-medium text-heading">{t("account.switch")}</p>
        <p className="mt-1 text-xs text-muted">{t("providerToggleHint")}</p>
      </div>
      <Switch checked={provider.provider_enabled !== false} disabled={toggle.isPending}
        label={t("account.switch")} onChange={enabled => toggle.mutate(enabled)} />
    </div>}
    {toggle.error && <QueryError compact error={toggle.error} />}
    <dl className="mt-3 grid gap-3 text-xs sm:grid-cols-2">
      {(["name", "base_url", "api_type", "proxy_mode", "media_protocol"] as const)
        .filter(key => !provider.account || key !== "media_protocol").map((key) => <div key={key} className="min-w-0">
        <dt className="text-muted">{t(`providerFields.${key}`)}</dt>
        <dd className="mt-1 break-words text-foreground">{key === "proxy_mode" ? t(`config:network.${provider.proxy_mode}`) : provider[key] || "—"}</dd>
      </div>)}
    </dl>
    {editing && <ProviderEditor provider={provider} onClose={() => setEditing(false)} />}
  </section>;
}
