import { useDeferredValue, useMemo, useState } from "react";
import { ChevronRight, FileDiff, Search } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button, Input } from "@/components/ui";
import { Pagination, totalPages } from "@/components/common/Pagination";
import { gitErrorKey } from "./api";

export function GitErrorMessage({ error, retry }: { error: unknown; retry?: () => void }) {
  const { t } = useTranslation("devops");
  return <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-danger/30 bg-danger-subtle p-3 text-sm text-danger">
    <span>{t([ "git.errors." + gitErrorKey(error), "git.errors.unavailable" ])}</span>
    {retry && <Button size="sm" onClick={retry}>{t("common:retry")}</Button>}
  </div>;
}

export interface FileRow { path: string; label: string }

export function GitFiles({ rows, onSelect, empty }: { rows: FileRow[]; onSelect: (path: string) => void; empty: string }) {
  const { t } = useTranslation("devops");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const query = useDeferredValue(search.trim().toLowerCase());
  const filtered = useMemo(() => query ? rows.filter(row => row.path.toLowerCase().includes(query)) : rows, [rows, query]);
  const size = 30;
  const current = Math.min(page, totalPages(filtered.length, size));
  if (!rows.length) return <p className="rounded-xl border border-dashed border-border p-5 text-sm text-muted">{empty}</p>;
  return <div className="space-y-3">
    <label className="relative block"><Search size={15} aria-hidden="true" className="pointer-events-none absolute left-3 top-3 text-muted" />
      <Input type="search" className="h-10 pl-9" placeholder={t("git.search")} aria-label={t("git.search")}
        value={search} onChange={event => { setSearch(event.target.value); setPage(1); }} /></label>
    <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
      {filtered.slice((current - 1) * size, current * size).map(row => <li key={row.path}>
        <button type="button" onClick={() => onSelect(row.path)} className="flex min-h-12 w-full items-center gap-3 px-3 py-2 text-left transition-colors hover:bg-hover">
          <FileDiff size={17} className="shrink-0 text-muted" /><span className="min-w-0 flex-1">
            <span className="block font-mono text-sm text-heading wrap-anywhere">{row.path}</span>
            <span className="block text-xs text-muted">{row.label}</span></span><ChevronRight size={15} className="shrink-0 text-muted" />
        </button></li>)}
      {!filtered.length && <li className="p-4 text-sm text-muted">{t("git.noMatches")}</li>}
    </ul>
    {filtered.length > size && <Pagination page={current} total={filtered.length} pageSize={size} onChange={setPage} />}
  </div>;
}
