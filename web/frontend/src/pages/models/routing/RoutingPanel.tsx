import { useState } from "react";
import { ChevronRight, History, Route, ShieldCheck } from "lucide-react";
import { useTranslation } from "react-i18next";
import { PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { TabBar } from "@/components/common/TabBar";
import { Switch } from "@/components/ui";
import type { RoutePurpose, RoutingSettings } from "@/lib/types";
import { cn } from "@/lib/utils";
import { defaultProvider, type RuleTarget } from "./rules";
import { RuleEditor } from "./RuleEditor";
import { RouteHistory } from "./RouteHistory";
import { useRouting, useSaveRouting } from "./useRouting";

function PurposeSummary({ item, settings }: { item: RoutePurpose; settings: RoutingSettings }) {
  const { t } = useTranslation("models");
  const rule = settings.policy.purposes[item.id];
  if (!rule || !rule.enabled) return <span className="text-xs text-muted">{t(rule ? "routing.inactive" : "routing.inherit")}</span>;
  const [first, ...rest] = rule.models;
  return <span className="flex min-w-0 flex-wrap items-center gap-1.5 text-xs">
    <span className={cn("max-w-full truncate font-medium", first ? "text-accent" : rule.include_remaining ? "text-muted" : "text-warn")}
      title={rule.models.join(" → ")}>{first ?? t(rule.include_remaining ? "routing.inherit" : "routing.noCandidate")}</span>
    {rest.length > 0 && <span className="text-muted">+{rest.length}</span>}
    {rule.effort && <span className="rounded bg-secondary px-1.5 py-0.5">{rule.effort}</span>}
    {rule.temperature != null && <span className="rounded bg-secondary px-1.5 py-0.5">
      {t("sampling.current", { value: rule.temperature })}
    </span>}
    {!rule.include_remaining && <span className="text-muted">{t("routing.exclusive")}</span>}
    {!rule.allow_metered_fallback && <span className="text-muted">{t("routing.noMetered")}</span>}
  </span>;
}

function PurposeList({ settings, edit }: { settings: RoutingSettings; edit: (target: RuleTarget) => void }) {
  const { t } = useTranslation("models");
  return <>
    <p className="text-xs leading-relaxed text-muted">{t("routing.purposeHint")}</p>
    {[false, true].map(background => <section key={String(background)} className="space-y-2">
      <h3 className="text-sm font-semibold text-heading">{t(background ? "routing.background" : "routing.foreground")}</h3>
      <div className="grid grid-cols-1 gap-2 lg:grid-cols-2">
        {settings.purposes.filter(p => p.background === background).map(item => {
          const name = t(`routing.purpose.${item.id}`, { defaultValue: item.id });
          return <button key={item.id} type="button" aria-label={t("routing.edit", { name })}
            onClick={() => edit({ settings, type: "purposes", item })}
            className="flex min-w-0 items-center gap-3 rounded-xl border border-border bg-card px-4 py-3 text-left hover:border-border-strong hover:bg-hover">
            <span className="min-w-0 flex-1 space-y-1">
              <span className="block text-sm font-medium text-heading">{name}</span>
              <PurposeSummary item={item} settings={settings} />
            </span>
            <ChevronRight size={16} className="shrink-0 text-muted" />
          </button>;
        })}
      </div>
    </section>)}
  </>;
}

function ProviderList({ settings, edit }: { settings: RoutingSettings; edit: (target: RuleTarget) => void }) {
  const { t } = useTranslation("models");
  return <section className="space-y-3">
    <p className="text-xs leading-relaxed text-muted">{t("routing.providerIntro")}</p>
    {settings.providers.length === 0 && <p className="py-6 text-center text-sm text-muted">{t("routing.noProviders")}</p>}
    {settings.providers.map(item => {
      const rule = settings.policy.providers[item.id] ?? defaultProvider;
      return <button key={item.id} type="button" aria-label={t("routing.edit", { name: item.name })}
        className="flex w-full min-w-0 items-center gap-3 rounded-xl border border-border bg-card p-4 text-left hover:border-border-strong hover:bg-hover"
        onClick={() => edit({ settings, type: "providers", item })}>
        <span className="flex min-w-0 flex-1 flex-col gap-2 md:flex-row md:items-center">
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-semibold">{item.name}</span>
            <span className="block truncate text-xs text-muted">{item.id}{!item.active && " · " + t("routing.off")}</span>
          </span>
          <span className="flex shrink-0 flex-wrap items-center gap-2 text-xs text-muted">
            <span className="rounded-md bg-accent-subtle px-2 py-1 text-accent">{t(`routing.billing.${item.billing}`)}</span>
            {t(rule.allow_background ? "routing.backgroundOn" : "routing.backgroundOff")}
            <span aria-hidden="true">·</span>{t(rule.accept_fallback ? "routing.accept" : "routing.noFallback")}
          </span>
        </span>
        <ChevronRight size={16} className="shrink-0 text-muted" />
      </button>;
    })}
  </section>;
}

export default function RoutingPanel() {
  const { t } = useTranslation("models");
  const [tab, setTab] = useState<"purposes" | "providers" | "history">("purposes");
  const [target, edit] = useState<RuleTarget | null>(null);
  const query = useRouting();
  const save = useSaveRouting();
  const settings = query.data;
  return <div className="min-w-0 space-y-4">
    {query.isPending && <PageSkeleton />}
    {query.error && <QueryError error={query.error} retry={() => void query.refetch()} />}
    {settings && <section className="flex items-center justify-between gap-4 rounded-xl border border-border bg-card p-4">
      <div className="min-w-0 space-y-1">
        <h3 className="flex items-center gap-2 text-sm font-semibold text-heading">
          <ShieldCheck size={17} className="shrink-0 text-accent" />{t("routing.allowMetered")}
        </h3>
        <p className="text-xs leading-relaxed text-muted">{t("routing.globalHint")}</p>
      </div>
      <Switch label={t("routing.allowMetered")} checked={settings.policy.allow_metered_fallback} disabled={save.isPending}
        onChange={allow_metered_fallback => save.mutate({ policy: { ...settings.policy, allow_metered_fallback }, revision: settings.revision })} />
    </section>}
    {save.error && <QueryError compact error={save.error} retry={() => { save.reset(); void query.refetch(); }} />}
    <TabBar activeTab={tab} onChange={setTab} tabs={[
      { key: "purposes", label: t("routing.purposes"), icon: Route },
      { key: "providers", label: t("routing.providers"), icon: ShieldCheck },
      { key: "history", label: t("routing.history"), icon: History },
    ]} />
    {settings && tab === "purposes" && <PurposeList settings={settings} edit={edit} />}
    {settings && tab === "providers" && <ProviderList settings={settings} edit={edit} />}
    {tab === "history" && <RouteHistory />}
    {target && <RuleEditor target={target} onClose={() => edit(null)} />}
  </div>;
}
