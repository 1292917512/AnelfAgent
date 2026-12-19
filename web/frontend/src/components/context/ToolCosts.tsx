import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { ContextSnapshotData } from "@/lib/types";

export function ToolCosts({ snapshot }: { snapshot: ContextSnapshotData }) {
  const { t } = useTranslation("context");
  const [filter, setFilter] = useState("");
  const costs = snapshot.tool_costs;
  if (!costs) return <div className="px-3 pb-3 text-xs break-words">{snapshot.tool_names.join(" · ")}</div>;
  const groups = new Map<string, { tokens: number; items: typeof costs }>();
  const query = filter.trim().toLowerCase();
  for (const item of costs) {
    const group = item.group || t("tools.other");
    if (!`${group} ${item.name}`.toLowerCase().includes(query)) continue;
    const row = groups.get(group) ?? { tokens: 0, items: [] };
    row.tokens += item.tokens;
    row.items.push(item);
    groups.set(group, row);
  }
  const rows = [...groups].sort((a, b) => b[1].tokens - a[1].tokens);
  const delta = snapshot.tool_token_delta;
  return <div className="space-y-2 px-3 pb-3 text-xs tabular-nums">
    <div className="flex flex-wrap items-center gap-2">
      <input type="search" value={filter} onChange={e => setFilter(e.target.value)}
        aria-label={t("tools.filter")} placeholder={t("tools.filter")}
        className="min-w-0 flex-1 rounded border border-border bg-elevated px-2 py-1" />
      <span>{t("tools.estimate", { tokens: rows.reduce((n, [, r]) => n + r.tokens, 0) })}</span>
      {!query && delta != null && <span className="text-muted">{t("tools.delta", { delta: delta > 0 ? `+${delta}` : delta })}</span>}
    </div>
    {rows.map(([group, row]) => <section key={group}>
      <div className="flex justify-between gap-2"><strong>{group} ({row.items.length})</strong>
        <span>{t("tools.estimate", { tokens: row.tokens })}</span></div>
      <div className="mt-1 flex flex-wrap gap-1">
        {row.items.sort((a, b) => b.tokens - a.tokens).map(item =>
          <span key={item.name} className="break-all rounded bg-elevated px-1.5 py-0.5 font-mono text-muted">
            {item.added && <b className="text-accent">{t("tools.new")} </b>}{item.name} · {item.tokens}
          </span>)}
      </div>
    </section>)}
  </div>;
}
