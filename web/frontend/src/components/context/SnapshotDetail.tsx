import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "@/lib/utils";
import type { ContextSnapshotData } from "@/lib/types";
import { ToolCosts } from "@/components/context/ToolCosts";
import { SnapshotSectionBlock } from "@/components/common/SnapshotBlocks";
import { ContextWindow } from "./ContextWindow";
import { cachePercent, CacheRequestDetail } from "./CacheMetrics";
import { ChevronDown, ChevronRight, Zap } from "lucide-react";

interface SnapshotDetailProps {
  snapshot: ContextSnapshotData;
}

export function SnapshotDetail({ snapshot }: SnapshotDetailProps) {
  const { t } = useTranslation("context");
  const [showTools, setShowTools] = useState(false);

  const totalSectionTokens = snapshot.sections.reduce((s, sec) => s + sec.estimated_tokens, 0);

  return (
    <div className="space-y-4">
      <ContextWindow snapshot={snapshot} />
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs text-muted">
        <span className="break-all font-mono text-foreground">{snapshot.model}</span>
        <span>{snapshot.message_count} {t("stats.messages")} · {snapshot.tool_count} {t("stats.tools")}</span>
        <time>{new Date(snapshot.captured_at * 1000).toLocaleString()}</time>
        {snapshot.scope && <span className="break-all">{snapshot.scope}</span>}
      </div>

      {/* 缓存观测：本次响应与捕获前的聚合参考分开展示 */}
      {snapshot.cache && (() => {
        const call = snapshot.call_id && snapshot.cache.call?.call_id === snapshot.call_id
          ? snapshot.cache.call : null;
        const unobs = !!call?.unobservable;
        const recent = snapshot.cache.recent;
        const measured = recent.observable_count ?? recent.sample_count - (recent.unobservable_count ?? 0);
        return (
          <div className="p-3 rounded-lg bg-elevated border border-border space-y-2">
            <p className="text-xs font-semibold text-heading">{t("cache.title")}</p>
            <div className="grid grid-cols-[repeat(auto-fit,minmax(105px,1fr))] gap-2 text-center">
              <div>
                <p className={cn("text-sm font-bold font-mono", (!call || unobs) ? "text-muted" : "text-ok")}>
                  {unobs ? "—" : call ? `${Math.round(call.cache_hit_rate * 100)}%` : "—"}
                </p>
                <p className="text-[10px] text-muted mt-0.5">
                  {t("cache.callHitRate")}
                </p>
              </div>
              <div>
                <p className="text-sm font-bold text-heading font-mono">
                  {call && !unobs ? call.cache_read_input_tokens.toLocaleString() : "—"}
                </p>
                <p className="text-[10px] text-muted mt-0.5">{t("cache.callReadTokens")}</p>
              </div>
              {call && !unobs && call.cache_creation_input_tokens > 0 && <div>
                <p className="text-sm font-bold text-heading font-mono">{call.cache_creation_input_tokens.toLocaleString()}</p>
                <p className="text-[10px] text-muted mt-0.5">{t("cache.callWrittenTokens")}</p>
              </div>}
              <div>
                <p className="text-sm font-bold text-heading font-mono">
                  {cachePercent(measured ? recent.avg_cache_hit_rate : null)}
                </p>
                <p className="text-[10px] text-muted mt-0.5">
                  {t("cache.avgHitRate", { count: measured })}
                </p>
              </div>
              {recent.weighted_cache_hit_rate != null && <div>
                <p className="text-sm font-bold text-heading font-mono">{cachePercent(recent.weighted_cache_hit_rate)}</p>
                <p className="text-[10px] text-muted mt-0.5">{t("cache.priorWeighted")}</p>
              </div>}
              <div>
                <p className="text-sm font-bold text-heading font-mono">
                  {snapshot.cache.estimated_cacheable_prefix_tokens != null
                    ? `~${snapshot.cache.estimated_cacheable_prefix_tokens.toLocaleString()}t`
                    : "—"}
                </p>
                <p className="text-[10px] text-muted mt-0.5">{t("cache.stablePrefix")}</p>
              </div>
              <div>
                <p className="text-sm font-bold font-mono text-heading">
                  {snapshot.cache.expected_prefix_tokens != null
                    ? `~${snapshot.cache.expected_prefix_tokens.toLocaleString()}t`
                    : "—"}
                </p>
                <p className="text-[10px] text-muted mt-0.5">{t("cache.expectedPrefix")}</p>
              </div>
            </div>
            {snapshot.cache.request && <CacheRequestDetail request={snapshot.cache.request} />}
            {unobs && (
              <p className="text-[10px] text-muted">
                {t("cache.unobservable", { model: call?.model ?? "" })}
              </p>
            )}
            {!call && (
              <p className="text-[10px] text-muted">
                {t(`cache.state.${snapshot.cache.status ?? "unlinked"}`)}
              </p>
            )}
          </div>
        );
      })()}

      {/* 工具清单 */}
      <div className="border border-border rounded-lg">
        <button
          onClick={() => setShowTools(!showTools)}
          aria-expanded={showTools}
          className="flex items-center gap-2 w-full px-3 py-2 text-xs text-muted hover:text-foreground"
        >
          {showTools ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
          <span>{t("tools.title")} ({snapshot.tool_count})</span>
        </button>
        {showTools && (
          <ToolCosts snapshot={snapshot} />
        )}
      </div>

      {/* 分类 sections（按 wire 顺序 = 发送给模型的真实顺序） */}
      <div className="space-y-2">
        <div className="flex items-center justify-between px-1">
          <span className="text-xs font-semibold text-heading">{t("sections.title")}</span>
          <span className="text-[10px] text-muted font-mono">~{totalSectionTokens}t</span>
        </div>
        {snapshot.prefix_break && snapshot.prefix_break.layer != null && (
          <div className="flex items-center gap-1.5 px-3 py-1.5 rounded border border-amber-500/40 bg-amber-500/10 text-[11px] text-warn">
            <Zap size={11} className="shrink-0" />
            <span>
              {t("sections.breakBanner", {
                label: snapshot.prefix_break.label ?? snapshot.prefix_break.layer,
                index: snapshot.prefix_break.index ?? 0,
                tokens: (snapshot.prefix_break.before_tokens ?? 0).toLocaleString(),
              })}
            </span>
          </div>
        )}
        {snapshot.prefix_break && snapshot.prefix_break.layer == null && (
          <div className="px-3 py-1.5 rounded border border-emerald-500/30 bg-emerald-500/10 text-[11px] text-ok">
            {t("sections.stableAll")}
          </div>
        )}
        {snapshot.sections.map((section, index) => (
          <SnapshotSectionBlock
            key={`${section.layer}-${index}`}
            section={section}
            totalTokens={totalSectionTokens}
            prefixBreak={snapshot.prefix_break ?? null}
          />
        ))}
      </div>
    </div>
  );
}
