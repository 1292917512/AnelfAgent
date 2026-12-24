/**
 * ContextChip — 上下文用量状态（context %）。
 *
 * 数据来自内核 context_usage 事件（usage 锚定：API 真实用量优先）。
 * 颜色：>90% 红（临近压缩），>70% 黄，其余灰。
 * 同一事件提供本次实际思考档位及可观测的缓存命中率，无需订阅思维追踪。
 */
import { useTranslation } from "react-i18next";
import { useChatStore } from "@/stores/chat-store";
import { useWorkbenchStore } from "@/stores/workbench-store";
import { cn } from "@/lib/utils";
import { formatTokensCompact } from "@/lib/format";
import { effortKey } from "@/lib/reply-reasoning";

export function ContextChip() {
  const { t } = useTranslation("chat");
  const { t: modelText } = useTranslation("models");
  const usage = useChatStore((s) => s.buckets[s.activeChatId]?.contextUsage);
  if (!usage) return null;

  const pct = usage.threshold > 0 && usage.percent != null ? Math.min(999, Math.round(usage.percent)) : null;
  const estimate = usage.tokens_estimated ? "≈" : "";
  const tokens = estimate + formatTokensCompact(usage.tokens);
  const observable = usage.cache_observable ?? (usage.cache_read_input_tokens ?? 0) > 0;
  const hitRate = observable ? usage.cache_hit_rate : undefined;
  return (
    <button type="button" onClick={() => useWorkbenchStore.getState().setActiveTab("context")}
      title={pct == null ? t("contextUsage.unknownThreshold") : t("contextUsage.title", {
        tokens, threshold: formatTokensCompact(usage.threshold),
      })}
      className={cn(
        "text-xs font-mono px-2 py-1 rounded-full border shrink-0",
        pct != null && pct >= 90
          ? "border-red-400/50 text-red-500"
          : pct != null && pct >= 70
            ? "border-yellow-400/50 text-yellow-600"
            : "border-border text-muted",
      )}
    >
      {pct == null ? t("contextUsage.tokens", { tokens }) : t("contextUsage.label", { pct: estimate + pct })}
      {usage.reasoning_effort != null && <span className="ml-1">
        {t("contextUsage.effort", { level: modelText(effortKey(usage.reasoning_effort)) })}
      </span>}
      {hitRate != null && (
        <span className={cn("ml-1", hitRate > 0 && "text-emerald-500")}>
          {t("contextUsage.cache", { pct: Math.round(hitRate * 100) })}
        </span>
      )}
    </button>
  );
}

