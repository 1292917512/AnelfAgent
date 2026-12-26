import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, LogIn, LogOut, RefreshCw, ShieldCheck } from "lucide-react";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { Button, Modal, Switch, toast } from "@/components/ui";
import { providersApi } from "@/lib/api";
import { useRefreshModels } from "@/lib/model-queries";
import { readLocal, writeLocal } from "@/lib/storage";
import type { ProviderConfig } from "@/lib/types";

type Action = Parameters<typeof providersApi.accountAction>[1];

function PlanNotice({ provider }: { provider: ProviderConfig }) {
  const { t } = useTranslation("models");
  const key = "anelf.planNotice.v1." + provider.api_type;
  const [open, setOpen] = useState(() => !readLocal(key));
  const close = () => { writeLocal(key, "1"); setOpen(false); };
  const title = provider.account?.title;
  return <Modal open={open} onClose={close} title={t("account.welcome", { title })}
    footer={<Button variant="primary" onClick={close}>{t("account.gotIt")}</Button>}>
    <p className="text-sm leading-relaxed text-heading">{t("account.welcomeBody", { title })}</p>
    <a className="mt-3 inline-flex items-center gap-1 text-sm text-accent hover:underline"
      href={provider.account?.usage_url} target="_blank" rel="noreferrer">
      {t("account.usage")}<ExternalLink size={14} /></a>
  </Modal>;
}

export function useConnection(provider: ProviderConfig) {
  const key = ["providerAccount", provider.id];
  const qc = useQueryClient();
  const refresh = useRefreshModels();
  const { t } = useTranslation("models");
  const query = useQuery({
    queryKey: key,
    enabled: !!provider.account,
    queryFn: ({ signal }) => providersApi.account(provider.id, signal).then(res => res.data),
    refetchInterval: q => q.state.data?.pending ? 1000 : q.state.data?.authorized ? 30000 : false,
    retry: false,
    throwOnError: false,
  });
  const pending = useRef("");
  useEffect(() => {
    if (!query.data) return;
    if (query.data.pending) {
      pending.current = provider.id;
    } else if (pending.current === provider.id) {
      pending.current = "";
      qc.removeQueries({ queryKey: ["remoteModels", provider.id] });
      void refresh();
    }
  }, [query.data, provider.id, qc, refresh]);
  const action = useMutation({
    mutationFn: (operation: Action) => providersApi.accountAction(provider.id, operation).then(res => res.data),
    retry: false,
    onSuccess: async (status, op) => {
      await qc.cancelQueries({ queryKey: key });
      qc.setQueryData(key, status);
      if (op === "login" || op === "logout") qc.removeQueries({ queryKey: ["remoteModels", provider.id] });
      if (status.revoked === false) toast.info(t("account.revokeUnknown"));
      if (["login", "enable", "disable", "logout", "resume"].includes(op)) {
        await Promise.all([refresh(), qc.invalidateQueries({ queryKey: ["providers"] })]);
      }
    },
    onError: () => { void query.refetch(); },
  });
  return { query, action };
}

export function AccountConnection({ provider, connection }: {
  provider: ProviderConfig; connection: ReturnType<typeof useConnection>;
}) {
  const { t } = useTranslation(["models", "common"]);
  const { query, action } = connection;
  const state = query.data;
  const spec = provider.account;
  if (!spec) return null;
  const busy = action.isPending || !!state?.pending;
  const enabled = !!provider.account_enabled;
  const title = spec.title;
  const usage = <a href={spec.usage_url} target="_blank" rel="noreferrer"
    className={state?.paused
      ? "ml-auto inline-flex items-center gap-1 rounded-md bg-accent px-3 py-2 text-xs font-medium text-primary-foreground hover:bg-accent-hover"
      : "ml-auto inline-flex items-center gap-1 text-xs text-accent hover:underline"}>
    {t("account.usage")}<ExternalLink size={13} /></a>;
  return <section className="space-y-3 rounded-lg border border-border bg-elevated p-4">
    {state?.authorized && !state.pending && !state.paused && <PlanNotice key={provider.api_type} provider={provider} />}
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="min-w-0">
        <h4 className="flex items-center gap-2 text-sm font-semibold text-heading"><ShieldCheck size={16} className="text-accent" />
          {t("account.title", { title })}</h4>
        <p role="status" className="mt-1 break-all text-xs text-muted">
          {state?.account && <span className="mr-2 font-medium text-heading">{state.account}</span>}
          {query.isPending ? t("common:loading") : state?.pending ? t("account.pending")
            : state?.authorized ? t("account.connected") : state?.signed_in ? t("account.noPermission") : t("account.out")}
        </p>
      </div>
      <div className="flex items-center gap-2 text-xs font-medium">
        {t("account.switch")}
        <Switch label={t("account.switch")} checked={enabled} disabled={busy || (!enabled && !state?.authorized)}
          onChange={on => action.mutate(on ? "enable" : "disable")} />
      </div>
    </div>
    <p className="text-xs leading-relaxed text-muted">{t("account.guide", { title })}</p>
    {spec.usage_scope === "registration" && <details className="text-xs leading-relaxed text-muted">
      <summary className="cursor-pointer font-medium text-heading">{t("deviceScope.title")}</summary>
      <ul className="mt-1 list-disc space-y-1 pl-4">
        <li>{t("deviceScope.host")}</li>
        <li>{t("deviceScope.limit", { title })}</li>
        <li>{t("deviceScope.logout", { title })}</li>
      </ul>
      {spec.disconnect_help_url && <a href={spec.disconnect_help_url} target="_blank" rel="noreferrer"
        className="mt-2 inline-flex items-center gap-1 text-accent hover:underline">
        {t("deviceScope.disconnectHelp", { title })}<ExternalLink size={13} /></a>}
    </details>}
    {state?.paused && <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-secondary p-3 text-xs text-warn">
      <span>{state.until ? t("account.cooldown", { time: new Date(state.until * 1000).toLocaleString() }) : t("account.paused")}</span>
      {usage}
      <Button variant="ghost" size="sm" disabled={busy || !state.authorized} onClick={() => action.mutate("resume")}>
        <RefreshCw size={13} />{t("account.resume")}</Button></div>}
    {state?.error && <p role="alert" className="text-xs text-danger">{state.error}</p>}
    {(query.error || action.error) && <QueryError compact error={query.error || action.error} retry={() => void query.refetch()} />}
    <div className="flex flex-wrap items-center gap-2">
      {state?.pending ? <Button size="sm" disabled={action.isPending} onClick={() => action.mutate("cancel")}>{t("common:cancel")}</Button>
        : <Button size="sm" variant={state?.authorized ? "secondary" : "primary"} disabled={busy || !state}
          className={!state?.signed_in ? "bg-black text-white hover:bg-neutral-800 dark:bg-white dark:text-black dark:hover:bg-neutral-200" : undefined}
          onClick={() => action.mutate("login")}>{state?.signed_in && <LogIn size={14} />}
          {t(state?.signed_in ? "account.reauthorize" : "account.login", { title })}</Button>}
      {state?.signed_in && <Button variant="ghost" size="sm" disabled={busy} onClick={() => action.mutate("logout")}>
        <LogOut size={14} />{t("account.logout")}</Button>}
      {!state?.paused && usage}
    </div>
  </section>;
}
