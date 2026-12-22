import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Brain, FileText, MessagesSquare, ScrollText, Search } from "lucide-react";
import { searchApi } from "@/lib/api";
import { useQuery } from "@tanstack/react-query";
import { QueryError } from "@/components/common/AsyncState";
import { MemorySourceLink } from "@/components/common/MemorySourceLink";
import { Button, Input } from "@/components/ui";
import { memorySearchTarget } from "@/lib/memory-navigation";
import type { SearchGroup } from "@/lib/types";
import { useWorkbenchStore } from "@/stores/workbench-store";

const GROUP_ICONS: Record<SearchGroup, typeof Brain> = {
  memory: Brain,
  logs: ScrollText,
  files: FileText,
  conversations: MessagesSquare,
};

/** 全局搜索面板：聚合记忆 / 日志 / 文件 / 会话 */
export function SearchPanel() {
  const { t } = useTranslation("workbench");
  const searchSeed = useWorkbenchStore((s) => s.searchSeed);
  const setSearchSeed = useWorkbenchStore((s) => s.setSearchSeed);
  const openFile = useWorkbenchStore((s) => s.openFile);
  const [query, setQuery] = useState(searchSeed);
  const [submitted, setSubmitted] = useState(searchSeed.trim());
  const search = useQuery({
    queryKey: ["globalSearch", submitted],
    queryFn: ({ signal }) => searchApi.global(submitted, 10, signal).then((response) => response.data),
    enabled: !!submitted, throwOnError: false,
  });
  const result = submitted ? search.data : undefined;
  const loading = !!submitted && search.isFetching;
  useEffect(() => {
    if (!searchSeed) return;
    setQuery(searchSeed);
    setSubmitted(searchSeed.trim());
    setSearchSeed("");
  }, [searchSeed, setSearchSeed]);

  const unavailable = result?.unavailable?.map(key => t(`search.groups.${key}`)).join(" · ");
  const groups: { key: SearchGroup; count: number }[] = [
    { key: "memory", count: result?.memory.length ?? 0 },
    { key: "conversations", count: result?.conversations.length ?? 0 },
    { key: "logs", count: result?.logs.length ?? 0 },
    { key: "files", count: result?.files.length ?? 0 },
  ];

  return (
    <div className="flex flex-col h-full">
      <div className="p-3 border-b border-border shrink-0">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const next = query.trim();
            if (next && next === submitted && !loading) void search.refetch();
            else setSubmitted(next);
          }}
          className="relative"
        >
          <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-muted" />
          <Input
            value={query}
            onChange={(e) => { setQuery(e.target.value); if (!e.target.value.trim()) setSubmitted(""); }}
            aria-label={t("search.placeholder")}
            placeholder={t("search.placeholder")}
            className="pl-8"
          />
        </form>
      </div>

      <div className="flex-1 overflow-y-auto p-3 space-y-4">
        {loading && <p className="text-xs text-muted">{t("search.searching")}</p>}
        {submitted && search.error && <QueryError compact error={search.error} retry={() => void search.refetch()} />}
        {!loading && !result && !search.error && <p className="text-xs text-muted">{t("search.hint")}</p>}
        {!loading && unavailable && !search.error && (
          <div role="status" className="flex items-center gap-2 text-xs text-muted">
            {t("search.partial", { sources: unavailable })}
            <Button size="sm" variant="ghost" onClick={() => void search.refetch()}>{t("common:retry")}</Button>
          </div>
        )}
        {!loading && !unavailable && !search.error && result && groups.every((g) => g.count === 0) && (
          <p className="text-xs text-muted">{t("search.noResults")}</p>
        )}

        {result && groups.filter((g) => g.count > 0).map(({ key }) => {
          const Icon = GROUP_ICONS[key];
          return (
            <section key={key} className="space-y-1.5">
              <h4 className="flex items-center gap-1.5 text-[11px] font-semibold text-heading">
                <Icon size={12} /> {t(`search.groups.${key}`)}
              </h4>
              <div className="space-y-1">
                {key === "memory" && result.memory.map((m) => {
                  const { href, label } = memorySearchTarget(m);
                  return <div key={`${m.source}:${m.id}`} className="rounded-md border border-border bg-card px-2.5 py-1.5">
                    <div className="text-xs text-foreground break-all">{m.snippet}</div>
                    <div className="text-[11px] text-muted mt-0.5 break-all">
                      <MemorySourceLink to={href}>{label}</MemorySourceLink>
                      {m.memory_type && ` · ${m.memory_type}`}{m.tags.length > 0 && ` · ${m.tags.join(", ")}`}
                    </div>
                  </div>;
                })}
                {key === "conversations" && result.conversations.map((c) => (
                  <div key={c.id} className="rounded-md border border-border bg-card px-2.5 py-1.5">
                    <div className="text-xs text-foreground break-all">{c.snippet}</div>
                    <div className="text-[10px] text-muted mt-0.5">{c.scope} · {c.role} · {c.time}</div>
                  </div>
                ))}
                {key === "logs" && result.logs.map((l, i) => (
                  <div key={`${l.time}-${i}`} className="rounded-md border border-border bg-card px-2.5 py-1.5">
                    <div className="text-[11px] text-foreground line-clamp-2 break-all">{l.message}</div>
                    <div className="text-[10px] text-muted mt-0.5">{l.level}{l.tag && ` · ${l.tag}`} · {l.time}</div>
                  </div>
                ))}
                {key === "files" && result.files.map((f) => (
                  <button
                    key={f.path}
                    onClick={() => openFile(f.path)}
                    className="w-full text-left rounded-md border border-border bg-card px-2.5 py-1.5 hover:border-accent/50 transition-colors"
                  >
                    <div className="text-[11px] text-accent truncate">{f.path}</div>
                    {f.snippet && (
                      <div className="text-[10px] text-muted line-clamp-1 break-all mt-0.5">{f.snippet}</div>
                    )}
                  </button>
                ))}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
