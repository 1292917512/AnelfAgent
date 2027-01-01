import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, CalendarDays, Trash2 } from "lucide-react";
import { Button, ConfirmDialog, Input } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { memoryApi } from "@/lib/api";
import { ConversationSearch } from "./ConversationSearch";
import { ConversationTimeline } from "./ConversationTimeline";

export function ConversationReader({ scopeType, scopeId, listHref }: {
  scopeType: string; scopeId: string; listHref: string;
}) {
  const { t } = useTranslation("memory");
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const title = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => { title.current?.focus({ preventScroll: true }); }, []);
  const keyword = params.get("find") ?? "";
  const from = params.get("from") ?? "";
  const to = params.get("to") ?? "";
  const [datesOpen, setDatesOpen] = useState(!!(from || to));
  const [removal, setRemoval] = useState<number | "all" | null>(null);
  const updateFilters = (changes: Record<string, string>) => setParams(current => {
    const next = new URLSearchParams(current);
    for (const [key, value] of Object.entries(changes)) {
      if (value) next.set(key, value);
      else next.delete(key);
    }
    return next;
  }, { replace: true, state: location.state });

  const remove = useMutation({
    mutationFn: (target: number | "all") => target === "all"
      ? memoryApi.conv.clear(scopeType, scopeId) : memoryApi.conv.delete(target),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["convScopes"] });
      void client.invalidateQueries({ queryKey: ["convMessages", scopeType, scopeId] });
      setRemoval(null);
    },
  });
  const { reset } = remove;
  const confirmRemoval = useCallback((target: number | "all") => { reset(); setRemoval(target); }, [reset]);
  return <section className="flex h-full min-h-0 flex-col">
    <header className="mb-3 flex shrink-0 items-center gap-2 sm:gap-4">
      <Link to={listHref} replace aria-label={t("conversationList")} title={t("conversationList")}
        className="inline-flex min-h-10 min-w-10 shrink-0 items-center justify-center gap-2 rounded-lg text-sm font-medium text-accent hover:bg-accent-subtle sm:px-2"
        onClick={event => {
          if (location.state?.conversationList && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            void navigate(-1);
          }
        }}><ArrowLeft size={17} /><span className="hidden sm:inline">{t("conversationList")}</span></Link>
      <div className="min-w-0 flex-1 border-l border-border pl-3 sm:pl-4">
        <span className="block text-xs text-muted">{t(`archive.scopes.${scopeType}`, { defaultValue: scopeType })}</span>
        <h1 ref={title} tabIndex={-1} title={scopeId} className="line-clamp-2 text-base font-semibold tracking-tight text-heading outline-none [overflow-wrap:anywhere] md:text-lg">{scopeId}</h1>
      </div>
      <Button variant="ghost" size="sm" aria-label={t("clearConversation")} title={t("clearConversation")}
        className="shrink-0 hover:text-danger" onClick={() => confirmRemoval("all")}>
        <Trash2 size={15} /><span className="hidden sm:inline">{t("clearConversation")}</span>
      </Button>
    </header>
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-border bg-card shadow-sm">
      <div className="shrink-0 space-y-3 border-b border-border p-3 md:px-5">
        <div className="flex items-center justify-between gap-2">
          <ConversationSearch label={t("archive.searchMessages")} value={keyword} className="flex-1" onSearch={find => updateFilters({ find })} />
          <Button size="sm" variant="ghost" aria-label={t("archive.dates")} title={t("archive.dates")}
            className={from || to ? "text-accent" : undefined} aria-expanded={datesOpen} aria-controls="conversation-dates"
            onClick={() => setDatesOpen(!datesOpen)}><CalendarDays size={17} /><span className="hidden sm:inline">{t("archive.dates")}</span></Button>
        </div>
        {datesOpen && <div id="conversation-dates" className="grid grid-cols-2 items-end gap-2 sm:flex">
          <label className="min-w-0 text-xs text-muted sm:w-44">{t("dateFrom")}
            <Input type="date" className="mt-1 min-w-0" value={from} max={to || undefined} onChange={e => updateFilters({ from: e.target.value })} /></label>
          <label className="min-w-0 text-xs text-muted sm:w-44">{t("dateTo")}
            <Input type="date" className="mt-1 min-w-0" value={to} min={from || undefined} onChange={e => updateFilters({ to: e.target.value })} /></label>
          {(from || to) && <Button variant="ghost" size="sm" className="col-span-2 justify-self-end" onClick={() => updateFilters({ from: "", to: "" })}>{t("clearDates")}</Button>}
        </div>}
      </div>
      <ConversationTimeline key={JSON.stringify([keyword, from, to])} scopeType={scopeType} scopeId={scopeId}
        keyword={keyword} from={from} to={to} onDelete={confirmRemoval} />
    </div>
    <ConfirmDialog open={removal !== null} title={t(removal === "all" ? "clearConversation" : "archive.deleteMessage")} danger
      loading={remove.isPending} onClose={() => setRemoval(null)} onConfirm={() => { if (removal !== null) remove.mutate(removal); }}
      message={<><p>{t(removal === "all" ? "archive.confirmClear" : "archive.confirmDelete", { scope: scopeId })}</p>
        {remove.isError && <QueryError compact error={remove.error} title={t("common:requestFailed")} />}</>} />
  </section>;
}
