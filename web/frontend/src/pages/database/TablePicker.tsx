import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Lock, Search, Table2 } from "lucide-react";
import { Input, LoadingBlock } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import type { DbTableInfo } from "@/lib/types";
import { cn } from "@/lib/utils";

export function TablePicker({ tables, selected, onSelect, loading, error, retry, showShadow, onShadow }: {
  tables: readonly DbTableInfo[]; selected: string | null; onSelect: (table: string) => void;
  loading: boolean; error: unknown; retry: () => void; showShadow: boolean; onShadow?: (value: boolean) => void;
}) {
  const { t } = useTranslation("data");
  const [search, setSearch] = useState("");
  const needle = search.trim().toLocaleLowerCase();
  const matches = needle ? tables.filter(table => table.name.toLocaleLowerCase().includes(needle)) : tables;
  return <section className="overflow-hidden rounded-xl border border-border bg-card">
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2">
      <h2 className="flex items-center gap-2 text-sm font-semibold text-heading"><Table2 size={15} />{t("db.tableDirectory")}</h2>
      {onShadow && <label className="flex min-h-9 cursor-pointer items-center gap-2 text-xs text-muted">
        <input type="checkbox" checked={showShadow} onChange={event => onShadow(event.target.checked)} />{t("db.showShadow")}
      </label>}
    </div>
    {(tables.length > 0 || search) && <div className="relative m-2">
      <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
      <Input type="search" className="w-full pl-9" aria-label={t("db.findTable")} placeholder={t("db.findTable")}
        value={search} onChange={event => setSearch(event.target.value)} />
    </div>}
    {error != null && <QueryError compact error={error} retry={retry} />}
    {loading ? <LoadingBlock label={t("common:loading")} /> : !matches.length && !error ?
      <p role="status" className="p-4 text-center text-sm text-muted">{t(needle ? "common:noMatches" : "db.noTables")}</p> :
      <div className="max-h-[30dvh] overflow-y-auto lg:max-h-[46vh]">
        {matches.map(table => <button key={table.name} onClick={() => onSelect(table.name)} aria-pressed={selected === table.name}
          className={cn("flex min-h-10 w-full items-center gap-2 border-b border-border/50 px-3 py-2 text-left text-xs last:border-0",
            selected === table.name ? "bg-accent-subtle text-accent" : "text-foreground hover:bg-hover")}>
          <span className="min-w-0 truncate font-mono" title={table.name}>{table.name}</span>
          {table.readonly && <Lock size={12} className="shrink-0 text-muted" />}
          <span className="ml-auto shrink-0 tabular-nums text-muted">{table.row_count >= 0 ? table.row_count : "—"}</span>
        </button>)}
      </div>}
  </section>;
}
