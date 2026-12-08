/**
 * ContextChip — 上下文用量状态（context %）。
 *
 * 数据来自内核 context_usage 事件（usage 锚定：API 真实用量优先）。
 * 颜色：>90% 红（临近压缩），>70% 黄，其余灰。
 * 思维链追踪（监听）开启时，追加显示最近一次调用的实际思考档位和缓存命中率。
 */
import { useTranslation } from "react-i18next";
import { useChatStore } from "@/stores/chat-store";
import { useThinkingStore } from "@/stores/thinking-store";
import { useWorkbenchStore } from "@/stores/workbench-store";
import { cn } from "@/lib/utils";
import { formatTokensCompact } from "@/lib/format";
import { effortKey } from "@/lib/reply-reasoning";

export function ContextChip() {
  const { t } = useTranslation("chat");
  const { t: modelText } = useTranslation("models");
  const usage = useChatStore((s) => s.buckets[s.activeChatId]?.contextUsage);
  const tracingEnabled = useThinkingStore((s) => s.enabled);
  if (!usage || usage.threshold <= 0) return null;

  const pct = Math.min(999, Math.round(usage.percent));
  const hitRate = usage.cache_hit_rate ?? 0;
  const showCache = tracingEnabled && (usage.cache_read_input_tokens ?? 0) > 0;
  return (
    <button type="button" onClick={() => useWorkbenchStore.getState().setActiveTab("context")}
      title={t("contextUsage.title", {
        tokens: formatTokensCompact(usage.tokens),
        threshold: formatTokensCompact(usage.threshold),
      })}
      className={cn(
        "text-xs font-mono px-2 py-1 rounded-full border shrink-0",
        pct >= 90
          ? "border-red-400/50 text-red-500"
          : pct >= 70
            ? "border-yellow-400/50 text-yellow-600"
            : "border-border text-muted",
      )}
    >
      {t("contextUsage.label", { pct })}
      {tracingEnabled && usage.reasoning_effort != null && <span className="ml-1">
        {t("contextUsage.effort", { level: modelText(effortKey(usage.reasoning_effort)) })}
      </span>}
      {showCache && (
        <span className="ml-1 text-emerald-500">
          {t("contextUsage.cache", { pct: Math.round(hitRate * 100) })}
        </span>
      )}
    </button>
  );
}

