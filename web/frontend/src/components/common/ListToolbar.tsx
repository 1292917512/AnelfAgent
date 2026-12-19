import { useRef, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { Search, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Input, Button } from "@/components/ui";

export function ListToolbar({ search, onSearch, count, children, className, searchLabel }: {
  search: string; onSearch: (value: string) => void; count?: number; children?: ReactNode; className?: string; searchLabel?: string;
}) {
  const input = useRef<HTMLInputElement>(null);
  const { t } = useTranslation("common");
  return (
    <div className={cn("flex flex-wrap items-center gap-3", className)}>
      <div className="relative min-w-40 flex-1 sm:max-w-sm">
        <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
        <Input ref={input} type="search" value={search} onChange={(event) => onSearch(event.target.value)}
          aria-label={searchLabel ?? t("search")} placeholder={searchLabel ?? t("search")} className="w-full pl-9 pr-11 [&::-webkit-search-cancel-button]:hidden" />
        {search && <Button variant="ghost" size="icon" className="absolute right-0 top-1/2 -translate-y-1/2 md:right-1"
          title={t("clearFilters")} onClick={() => { onSearch(""); input.current?.focus(); }}><X size={14} /></Button>}
      </div>
      <span className="text-xs text-muted tabular-nums" role="status">{count !== undefined && t("resultsCount", { count })}</span>
      {children && <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center gap-2">{children}</div>}
    </div>
  );
}
