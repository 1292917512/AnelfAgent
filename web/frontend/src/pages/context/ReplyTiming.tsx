import { memo } from "react";
import { useTranslation } from "react-i18next";
import { ChevronDown, Timer } from "lucide-react";
import type { DiagnosticRun, ReplyLatency } from "@/lib/types";
import { cn, formatDurationMs } from "@/lib/utils";

export const ReplyLatencyPanel = memo(function ReplyLatencyPanel({ stats }: { stats: ReplyLatency }) {
  const { t } = useTranslation("context");
  const { phases, capacity, turns } = stats;
  const stages = Object.entries(phases);
  const largest = Math.max(1, ...stages.filter(([key]) => key !== "delivery").map(([, phase]) => phase.p50));
  const delivery = phases.delivery;
  return <details className="group rounded-xl border border-border bg-card text-xs">
    <summary className="flex cursor-pointer list-none items-center gap-3 px-4 py-3">
      <Timer aria-hidden size={16} className="shrink-0 text-accent" />
      <div className="flex min-w-0 flex-1 flex-wrap items-center justify-between gap-x-4 gap-y-1.5">
        <span className="font-medium text-heading">{t("diagnostics.latency.title")}</span>
        <span className="flex flex-wrap gap-x-2 gap-y-1 text-muted tabular-nums">
          {t("diagnostics.latency.observed", { delivered: delivery?.count ?? 0, turns })}
          {delivery && <strong className="font-medium text-foreground">
            {t("diagnostics.latency.median", { time: formatDurationMs(delivery.p50) })}
          </strong>}
        </span>
      </div>
      <ChevronDown aria-hidden size={14} className="shrink-0 text-muted group-open:rotate-180" />
    </summary>
    <div className="border-t border-border px-3 pb-3 pt-1 sm:px-4">
      <table className="w-full text-right text-muted tabular-nums" aria-label={t("diagnostics.latency.title")}>
        <thead><tr>
          {["phase", "count", "p50", "p95", "max"].map((label) =>
            <th key={label} scope="col" className="py-2 pl-2 font-medium first:pl-0 first:text-left">
              {t(`diagnostics.latency.${label}`)}
            </th>)}
        </tr></thead>
        <tbody className="divide-y divide-border/50">
          {stages.map(([key, phase]) =>
            <tr key={key} className={cn(key === "delivery" && "font-medium text-accent")}>
              <th scope="row" className="w-2/5 py-2 text-left font-normal">
                {t(`diagnostics.latency.stages.${key}`, { defaultValue: key })}
                {key !== "delivery" && <div aria-hidden className="mt-1.5 h-1 max-w-48 rounded-full bg-elevated">
                  <div className="h-full rounded-full bg-accent/70" style={{ width: `${phase.p50 / largest * 100}%` }} />
                </div>}
              </th>
              <td className="pl-2">{phase.count}</td>
              <td className="pl-2 text-foreground">{formatDurationMs(phase.p50)}</td>
              <td className="pl-2">{phase.p95 == null ? "—" : formatDurationMs(phase.p95)}</td>
              <td className="pl-2">{formatDurationMs(phase.max)}</td>
            </tr>)}
        </tbody>
      </table>
      <p className="mt-2 text-xs leading-relaxed text-muted">{t("diagnostics.latency.note", { capacity })}</p>
    </div>
  </details>;
});

export const TurnTimeline = memo(function TurnTimeline({ offsets, checkpoint }: {
  offsets: Record<string, number>;
  checkpoint?: DiagnosticRun["live_checkpoint"];
}) {
  const { t } = useTranslation("context");
  const label = (name: string) => t(`diagnostics.timing.${name}`, { defaultValue: name });
  return <div className="border-b border-border px-4 py-2 text-xs text-muted">
    <div className="mb-1.5 flex flex-wrap justify-between gap-1 font-medium">
      {t("diagnostics.timing.title")}
      {checkpoint && <span className="text-accent tabular-nums">
        {t("diagnostics.latency.last", { phase: label(checkpoint.name), time: formatDurationMs(checkpoint.elapsed_ms) })}
      </span>}
    </div>
    <dl aria-label={t("diagnostics.timing.title")} className="flex flex-wrap gap-x-4 gap-y-2">
      {Object.entries(offsets).map(([name, ms]) => <div key={name}>
        <dt>{label(name)}</dt>
        <dd className="font-mono text-foreground">{formatDurationMs(ms)}</dd>
      </div>)}
    </dl>
  </div>;
});
