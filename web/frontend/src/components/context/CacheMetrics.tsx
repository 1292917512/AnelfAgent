import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui";
import type { CacheAttempt, CacheGroup, CacheRequest, CacheStatsSummary, CacheWindowSummary, SnapshotStatus } from "@/lib/types";
import { formatDurationMs } from "@/lib/utils";

export function cachePercent(rate?: number | null) {
  return rate == null ? "—" : `${Number((rate * 100).toFixed(1))}%`;
}

const columns = ["coverage", "weighted", "uncached", "ttft"] as const;

function groupValues(row: CacheGroup) {
  return {
    coverage: `${row.observable_count ?? 0} / ${sampleCount(row)}`,
    weighted: cachePercent(row.weighted_cache_hit_rate),
    uncached: row.observable_count ? row.uncached_input_tokens?.toLocaleString() : "—",
    ttft: row.median_ttft_ms == null ? "—" : formatDurationMs(row.median_ttft_ms),
  };
}

function sampleCount(stats: Pick<CacheStatsSummary, "sample_count" | "missing_usage_count">) {
  return stats.sample_count + (stats.missing_usage_count ?? 0);
}

export function CacheOverview({ summary }: { summary: SnapshotStatus["provider_cache"] }) {
  const { t } = useTranslation("context");
  const [view, setView] = useState<"replies" | "allCalls">("replies");
  if (!summary || !sampleCount(summary)) return null;

  const reply = summary.reply && sampleCount(summary.reply) ? summary.reply : undefined;
  const showReplies = Boolean(reply && view === "replies");
  return (
    <div className="@container rounded-xl border border-border bg-card">
      {reply && (
        <div role="group" aria-label={t("cache.title")} className="flex flex-wrap gap-1 px-3 pt-3">
          {(["replies", "allCalls"] as const).map((key) => (
            <Button key={key} size="sm" aria-pressed={view === key} onClick={() => setView(key)}
                    variant={view === key ? "secondary" : "ghost"}>
              {t(`cache.${key}`)}
              <span className="tabular-nums">{cachePercent((key === "replies" ? reply : summary).weighted_cache_hit_rate)}</span>
            </Button>
          ))}
        </div>
      )}
      <CacheWindow summary={showReplies && reply ? reply : summary} replies={showReplies} />
    </div>
  );
}

function CacheWindow({ summary, replies }: { summary: CacheWindowSummary; replies: boolean }) {
  const { t } = useTranslation("context");
  const total = sampleCount(summary);
  const metrics = [
    [t("cache.weighted"), cachePercent(summary.weighted_cache_hit_rate)],
    [t("cache.average"), cachePercent(summary.observable_count ? summary.avg_cache_hit_rate : null)],
    [t("cache.uncached"), summary.observable_count ? summary.uncached_input_tokens?.toLocaleString() : "—"],
    [t("cache.coverage"), `${summary.observable_count ?? 0} / ${total}`],
  ];
  return (
    <details>
      <summary className="cursor-pointer rounded-xl px-4 py-3 text-xs text-muted">
        <span className="font-semibold text-heading">{t(replies ? "cache.replyOverview" : "cache.overview", { count: total })}</span>
        <span className="ml-2 text-accent">{t("cache.breakdown")}</span>
        <span className="mt-3 grid grid-cols-2 gap-3 @xl:grid-cols-4">
          {metrics.map(([label, value]) => <span key={label} className="min-w-0">
            <span className="block break-words text-base font-semibold tabular-nums text-heading">{value}</span>
            {label}
          </span>)}
        </span>
      </summary>
      <div className="border-t border-border px-4 py-3">
        <p className="mb-3 text-xs leading-relaxed text-muted">{t("cache.metricNote")}</p>
        <table className="block w-full break-words text-left text-xs tabular-nums [overflow-wrap:anywhere] @2xl:table @2xl:table-fixed @2xl:text-right">
          <thead className="sr-only text-muted @2xl:not-sr-only"><tr>
            <th className="w-[34%] pb-2 text-left font-medium">{t("cache.source")}</th>
            {columns.map((key) => <th key={key} className="pb-2 pl-3 font-medium">{t(`cache.${key}`)}</th>)}
          </tr></thead>
          <tbody className="block divide-y divide-border @2xl:table-row-group">
            {summary.groups?.map((row) => {
              const values = groupValues(row);
              return (
                <tr key={JSON.stringify([row.kind, row.model, row.phase, row.protocol, row.request_change])}
                    className="grid grid-cols-2 gap-2 py-3 last:pb-0 @2xl:table-row">
                  <th scope="row" className="col-span-2 text-left font-normal @2xl:py-2">
                    <span className="block font-mono text-heading">{row.model || "—"}</span>
                    <span className="text-muted">{[
                      t(`cache.kind.${row.kind}`, { defaultValue: row.kind }),
                      row.phase && t(`cache.phase.${row.phase}`), row.protocol,
                      row.request_change && t(`cache.changes.${row.request_change}`),
                    ].filter(Boolean).join(" · ")}</span>
                  </th>
                  {columns.map((key) => (
                    <td key={key} className="text-heading @2xl:pl-3">
                      <span aria-hidden="true" className="block text-muted @2xl:hidden">{t(`cache.${key}`)}</span>
                      {values[key]}
                    </td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </details>
  );
}

export function CacheRequestDetail({ request }: { request: CacheRequest }) {
  const { t } = useTranslation("context");
  const first = request.first_attempt;
  return (
    <div className="space-y-1.5 rounded-lg border border-border bg-card p-3 text-xs leading-relaxed text-muted">
      {first && <>
        <p className="font-medium text-heading">{t("cache.firstAttempt")}</p>
        <AttemptDetail request={first} />
        <p className="border-t border-border pt-2 font-medium text-heading">{t("cache.lastAttempt")}</p>
      </>}
      <AttemptDetail request={request} phase={request.phase} attempts={request.attempts} />
    </div>
  );
}

function AttemptDetail({ request, phase, attempts = 1 }: { request: CacheAttempt; phase?: string; attempts?: number }) {
  const { t } = useTranslation("context");
  const { tool_change: change, previous_tools: previous, shared_tools: shared, tool_count: count } = request;
  const fields = request.changed_fields?.map((field) => t(`cache.fields.${field}`, { defaultValue: field }));
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <strong className="text-heading">{t(`cache.changes.${change ?? "unknown"}`)}</strong>
        {count != null && <span className="tabular-nums">{t("stats.tools")} {previous == null ? count : `${previous} → ${count}`}</span>}
        {shared != null && <span>{t("cache.shared", { count: shared })}</span>}
        {phase && <span>{t(`cache.phase.${phase}`)}</span>}
        <span className="font-mono">{request.protocol}</span>
        {attempts > 1 && <span>{t("cache.attempts", { count: attempts })}</span>}
        {request.gap_ms != null && <span>{t("cache.gap", { duration: formatDurationMs(request.gap_ms) })}</span>}
      </div>
      {change === "append" && <p>{t("cache.appendNote")}</p>}
      {fields?.length ? <p>{t("cache.changedFields", { fields: fields.join(" · ") })}</p> : null}
    </div>
  );
}
