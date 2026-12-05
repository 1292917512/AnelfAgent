import { memo, useCallback, useLayoutEffect, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { MAX_LOG_ENTRIES } from "./log-buffer";
import { useTranslation } from "react-i18next";
import { ChevronDown, Copy, ScrollText } from "lucide-react";
import type { LogEntry } from "@/lib/types";
import { toast } from "@/components/ui";
import { cn } from "@/lib/utils";
import { highlightText } from "@/components/common/highlightText";

const LogRow = memo(function LogRow({ entry, keyword, highlighted, expanded, onExpand, onTagClick }: {
  entry: LogEntry; keyword: string; highlighted: boolean; expanded: boolean; onExpand: (seq: number) => void; onTagClick: (tag: string) => void;
}) {
  const { t } = useTranslation("status");
  const long = entry.message.length > 420 || entry.message.split("\n", 5).length > 4;
  const preview = long && !expanded && !keyword ? entry.message.slice(0, 420).split("\n", 4).join("\n") : entry.message;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(`[${entry.time}] ${entry.level} ${entry.tag ? `[${entry.tag}] ` : ""}${entry.message}`);
      toast.success(t("logsView.copied"));
    } catch { toast.error(t("logsView.copyFailed")); }
  };
  return <div className={cn("log-row", highlighted && "is-highlighted")} data-level={entry.level} data-seq={entry.seq}>
    <time title={entry.timestamp ? new Date(entry.timestamp * 1000).toLocaleString() : entry.time}>{entry.time}</time>
    <span className="log-level">{entry.level}</span>
    <span className="log-source">{entry.tag ? <button type="button" title={entry.tag} onClick={() => onTagClick(entry.tag)}>{entry.tag}</button> : "—"}</span>
    <div className="log-message"><span>{highlightText(preview, keyword)}</span>
      {long && !keyword && <button type="button" className="log-expand" aria-expanded={expanded} onClick={() => onExpand(entry.seq)}><ChevronDown size={12} className={expanded ? "rotate-180" : ""} />{t(expanded ? "logsView.collapse" : "logsView.expand")}</button>}
    </div>
    <button type="button" className="log-copy" title={t("logsView.copy")} aria-label={t("logsView.copy")} onClick={() => void copy()}><Copy size={13} /></button>
  </div>;
});

export function LogList({ filtered, keyword, following, paused, onFollowChange, highlightSeq, loading, onTagClick }: {
  filtered: LogEntry[]; keyword: string; following: boolean; paused: boolean; onFollowChange: (follow: boolean) => void;
  highlightSeq: number | null; loading: boolean; onTagClick: (tag: string) => void;
}) {
  "use no memo"; // 虚拟列表在滚动中原位更新测量，当前渲染必须读取实时窗口。
  const { t } = useTranslation("status");
  const viewport = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState<number[]>([]);
  const toggle = useCallback((seq: number) => setExpanded(old => old.includes(seq) ? old.filter(id => id !== seq) : [...old.slice(1 - MAX_LOG_ENTRIES), seq]), []);
  const getItemKey = useCallback((index: number) => filtered[index]?.seq ?? index, [filtered]);
  // eslint-disable-next-line react-hooks/incompatible-library -- TanStack 的实例按引用更新，组件已通过 use no memo 禁用缓存，实例仅在本组件内读取。
  const virtual = useVirtualizer({ count: filtered.length, getScrollElement: () => viewport.current,
    getItemKey, estimateSize: () => 50, overscan: 5, anchorTo: "end" });
  useLayoutEffect(() => {
    if (highlightSeq !== null) {
      const index = filtered.findIndex(entry => entry.seq === highlightSeq);
      if (index >= 0) virtual.scrollToIndex(index, { align: "center" });
    } else if (following && !paused && filtered.length) {
      virtual.scrollToEnd();
    }
  }, [filtered, following, paused, highlightSeq, virtual]);
  return <>
    <div className="logs-column-head" aria-hidden="true"><span>{t("logsView.time")}</span><span>{t("logsView.levels")}</span><span>{t("logsView.source")}</span><span>{t("logsView.message")}</span></div>
    <div ref={viewport} onScroll={e => { const el = e.currentTarget; onFollowChange(el.scrollHeight - el.scrollTop - el.clientHeight < 48); }}
      className="logs-scroll" role="region" aria-label={t("logsView.entries")} tabIndex={0}>
      {!filtered.length && <div className="logs-empty"><ScrollText size={28} /><p>{loading ? t("common:loading") : t("noMatchingLogs")}</p></div>}
      <div role="list" className="relative" style={{ height: virtual.getTotalSize() }}>
        {virtual.getVirtualItems().map(row => {
          const entry = filtered[row.index];
          if (!entry) return null;
          return <div key={row.key} ref={virtual.measureElement} data-index={row.index} role="listitem"
            aria-setsize={filtered.length} aria-posinset={row.index + 1} className="absolute inset-x-0 top-0" style={{ transform: `translateY(${row.start}px)` }}>
            <LogRow entry={entry} keyword={keyword} expanded={expanded.includes(entry.seq)} highlighted={entry.seq === highlightSeq}
              onExpand={toggle} onTagClick={onTagClick} />
          </div>;
        })}
      </div>
    </div>
  </>;
}
