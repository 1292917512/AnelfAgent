import { useQuery } from "@tanstack/react-query";
import { ChevronDown, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";
import { PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { SpeedReceipt } from "@/components/models/SpeedControls";
import { Button } from "@/components/ui";
import { modelsApi } from "@/lib/api";
import type { RouteRecord, RouteStep } from "@/lib/types";
import { cn } from "@/lib/utils";

function BuiltinDetails({ step }: { step: RouteStep }) {
  const { t } = useTranslation("models");
  const { builtin_tools: tools, builtin_events: events, builtin_fallback: fallback } = step;
  if (!tools?.length && !events?.length && !fallback) return null;
  return <div className="mt-1 space-y-0.5 break-words text-muted">
    {!!tools?.length && <p>{t("routing.builtin.offered", { names: tools.join(", ") })}</p>}
    {!!events?.length && <p>{t("routing.builtin.observed", { names: events.join(", ") })}</p>}
    {fallback && <p className="text-warn">{t(`routing.builtin.${fallback}`)}</p>}
    {step.intermediate_tokens != null && <p>{t("routing.builtin.tokens", { count: step.intermediate_tokens })}</p>}
  </div>;
}

function RecordRow({ entry }: { entry: RouteRecord }) {
  const { t } = useTranslation("models");
  const reason = (code: string) => t(`routing.reason.${code}`, { defaultValue: t("routing.reason.unknown") });
  const purpose = t(`routing.purpose.${entry.purpose}`, { defaultValue: entry.purpose });
  const time = new Date(entry.at * 1000);
  return <details className="group min-w-0 rounded-xl border border-border bg-card">
    <summary className="flex cursor-pointer list-none items-center gap-2 p-3 text-xs hover:bg-hover md:p-4">
      <span className="min-w-0 flex-1 space-y-1">
        <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="font-medium text-heading">{purpose}</span>
          <span className={cn("rounded-md bg-secondary px-1.5 py-0.5", entry.status === "failed" && "text-danger",
            entry.status === "ok" && (entry.fallback ? "text-warn" : "text-accent"))}>
            {entry.fallback ? t("routing.switched") : t(`routing.status.${entry.status}`)}
          </span>
          {entry.billing && <span className="text-muted">{t(`routing.billing.${entry.billing}`)}</span>}
          <SpeedReceipt report={entry} />
          {entry.steps.some(step => step.builtin_fallback) &&
            <span className="text-warn">{t("routing.builtin.badge")}</span>}
        </span>
        <span className="block truncate text-sm text-heading" title={entry.model_id}>
          {entry.fallback && <span className="text-muted">{entry.requested} → </span>}
          {entry.model_id || reason(entry.reason || "unavailable")}
        </span>
      </span>
      <span className="text-right tabular-nums text-muted">
        <time dateTime={time.toISOString()} title={time.toLocaleString()}>{time.toLocaleTimeString()}</time>
        <span className="mt-1 block">{entry.duration_ms.toLocaleString()} ms</span>
      </span>
      <ChevronDown size={14} className="shrink-0 text-muted group-open:rotate-180" />
    </summary>
    <div className="space-y-3 border-t border-border p-3 text-xs md:p-4">
      <div className="flex flex-wrap gap-x-4 gap-y-2 text-muted">
        {entry.provider_id && <span className="break-all">{entry.provider_id}</span>}
        {entry.effort && <span>{t("routing.actualEffort", { effort: entry.effort })}</span>}
        {entry.input_tokens != null && <span>{t("routing.tokensIn", { count: entry.input_tokens })}</span>}
        {entry.output_tokens != null && <span>{t("routing.tokensOut", { count: entry.output_tokens })}</span>}
      </div>
      <ol className="space-y-2">
        {entry.steps.map((step, index) => <li key={index} className="flex min-w-0 items-baseline gap-2">
          <span className="shrink-0 text-muted">{index + 1}</span>
          <div className="min-w-0 flex-1">
            <div className="break-all font-medium text-heading">{step.model_id}</div>
            <div className="mt-0.5 text-muted">
              {step.billing && t(`routing.billing.${step.billing}`) + " · "}
              {t(`routing.status.${step.outcome}`)}
              {step.reason && " · " + reason(step.reason)}
            </div>
            {entry.steps.length > 1 && <SpeedReceipt report={step} />}
            <BuiltinDetails step={step} />
          </div>
          <span className="shrink-0 tabular-nums text-muted">{step.duration_ms.toLocaleString()} ms</span>
        </li>)}
      </ol>
    </div>
  </details>;
}

export function RouteHistory() {
  const { t } = useTranslation(["models", "common"]);
  const query = useQuery({
    queryKey: ["modelRouteHistory"],
    queryFn: ({ signal }) => modelsApi.routeHistory(signal).then(r => r.data.recent),
    throwOnError: false, gcTime: 0, retry: false,
  });
  return <section className="min-w-0 space-y-2">
    <div className="flex items-center justify-between gap-3 pb-1">
      <p className="text-xs leading-relaxed text-muted">{t("routing.historyHint")}</p>
      <Button size="sm" className="shrink-0" loading={query.isFetching} onClick={() => void query.refetch()}>
        <RefreshCw size={13} />{t("common:refresh")}</Button>
    </div>
    {query.isPending && <PageSkeleton />}
    {query.error && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
    {query.data?.length === 0 && <p className="py-6 text-center text-sm text-muted">{t("routing.emptyHistory")}</p>}
    {query.data?.map((entry, i) => <RecordRow key={entry.at + "/" + i} entry={entry} />)}
  </section>;
}
