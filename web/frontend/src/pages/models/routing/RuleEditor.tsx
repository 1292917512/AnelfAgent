import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Button, ConfirmDialog, Modal, Select, Switch } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { useDialogSession } from "@/hooks/useDialogSession";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";
import { isApiConflict } from "@/lib/api/client";
import type { ProviderRule, RouteProvider } from "@/lib/types";
import { defaultProvider, defaultPurpose, reviseRule, type RuleTarget } from "./rules";
import { PurposeFields } from "./PurposeFields";
import { useSaveRouting } from "./useRouting";

function ProviderFields({ provider, value, onChange }: {
  provider: RouteProvider; value: ProviderRule; onChange: (rule: ProviderRule) => void;
}) {
  const { t } = useTranslation("models");
  const choices = ["auto", "metered", "subscription", "local"] as const;
  return <>
    <label className="block space-y-1.5 text-sm">
      <span>{t("routing.charge")}</span>
      {provider.fixed ? <span className="ml-3 text-accent">{t(`routing.billing.${provider.billing}`)}</span>
        : <Select className="w-full" aria-label={t("routing.charge")} value={value.billing} onChange={e => {
          const billing = choices.find(id => id === e.target.value);
          if (billing) onChange({ ...value, billing });
        }}>
          {choices.map(id => <option value={id} key={id}>{t(`routing.billing.${id}`)}</option>)}
        </Select>}
    </label>
    <p className="text-xs leading-relaxed text-muted">{t(provider.fixed ? "routing.fixed" : "routing.billingHint")}</p>
    <div className="flex items-center justify-between gap-3 text-sm">
      {t("routing.allowBackground")}
      <Switch label={t("routing.allowBackground")} checked={value.allow_background}
        onChange={allow_background => onChange({ ...value, allow_background })} />
    </div>
    <div className="flex items-center justify-between gap-3 text-sm">
      {t("routing.acceptFallback")}
      <Switch label={t("routing.acceptFallback")} checked={value.accept_fallback}
        onChange={accept_fallback => onChange({ ...value, accept_fallback })} />
    </div>
    <p className="text-xs leading-relaxed text-muted">{t("routing.providerHint")}</p>
  </>;
}

export function RuleEditor({ target, onClose }: { target: RuleTarget; onClose: () => void }) {
  const { t } = useTranslation(["models", "common"]);
  const { policy, revision } = target.settings;
  const id = target.item.id;
  const [draft, setDraft] = useState(policy);
  const session = useDialogSession(onClose);
  const save = useSaveRouting();
  const dirty = JSON.stringify(draft[target.type][id]) !== JSON.stringify(policy[target.type][id]);
  const guard = useDiscardChanges(dirty && session.surfaceProps.open, session.close, save.isPending);
  const conflict = isApiConflict(save.error);
  const name = target.type === "purposes" ? t(`routing.purpose.${id}`, { defaultValue: id }) : target.item.name;
  return <>
    <Modal {...session.surfaceProps} title={t("routing.edit", { name })} onClose={guard.requestClose}
      dismissible={!save.isPending} width="max-w-xl" footer={<>
        <Button size="sm" variant="ghost" className="mr-auto" disabled={save.isPending || !draft[target.type][id]}
          onClick={() => setDraft(reviseRule(draft, target.type, id))}>{t("common:reset")}</Button>
        <Button disabled={save.isPending} onClick={guard.requestClose}>{t("common:cancel")}</Button>
        <Button variant="primary" disabled={!dirty || conflict} loading={save.isPending}
          onClick={() => save.mutate({ policy: draft, revision }, { onSuccess: session.close })}>{t("common:save")}</Button>
      </>}>
      <fieldset className="min-w-0 space-y-4" disabled={save.isPending}>
        {target.type === "purposes"
          ? <PurposeFields purpose={target.item} policy={draft} value={draft.purposes[id] ?? defaultPurpose}
            onChange={rule => setDraft(reviseRule(draft, "purposes", id, rule))} />
          : <ProviderFields provider={target.item} value={draft.providers[id] ?? defaultProvider}
            onChange={rule => setDraft(reviseRule(draft, "providers", id, rule))} />}
        {conflict ? <p role="alert" className="text-sm text-warn">{t("routing.conflict")}</p>
          : save.error && <QueryError compact error={save.error} />}
      </fieldset>
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
  </>;
}
