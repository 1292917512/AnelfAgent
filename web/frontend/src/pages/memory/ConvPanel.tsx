import { useRef, type MutableRefObject } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, Clock3, MessageCircle, MessagesSquare, Users } from "lucide-react";
import { EmptyState, LoadingBlock } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { memoryApi } from "@/lib/api";
import { ConversationReader } from "./conversation/ConversationReader";
import { ConversationSearch } from "./conversation/ConversationSearch";
import { conversationPreview } from "./conversation/content";
import { highlightText } from "@/components/common/highlightText";

const DIRECTORY_SIZE = 18;

function directoryParams(keyword: string, page = 1) {
  const next = new URLSearchParams({ tab: "conv" });
  if (keyword) next.set("conv_q", keyword);
  if (page > 1) next.set("conv_page", String(page));
  return next;
}

export function ConvPanel() {
  const [params] = useSearchParams();
  const keyword = params.get("conv_q") ?? "";
  const page = Math.max(1, Number.parseInt(params.get("conv_page") ?? "", 10) || 1);
  const scopeType = params.get("scope_type");
  const scopeId = params.get("scope_id");
  const lastOpened = useRef("");
  const listHref = "?" + directoryParams(keyword, page);
  if (scopeType !== null && scopeId !== null) {
    return <ConversationReader key={JSON.stringify([scopeType, scopeId])}
      scopeType={scopeType} scopeId={scopeId} listHref={listHref} />;
  }
  return <ConversationDirectory keyword={keyword} page={page} focusTarget={lastOpened} />;
}

function ConversationDirectory({ keyword, page, focusTarget }: {
  keyword: string; page: number; focusTarget: MutableRefObject<string>;
}) {
  const { t, i18n } = useTranslation("memory");
  const [, setParams] = useSearchParams();
  const query = useQuery({
    queryKey: ["convScopes", keyword, page],
    throwOnError: false,
    queryFn: ({ signal }) => memoryApi.conv.scopes(keyword, DIRECTORY_SIZE + 1, (page - 1) * DIRECTORY_SIZE, signal).then(r => r.data),
    staleTime: 30_000,
  });
  const scopes = query.data?.slice(0, DIRECTORY_SIZE) ?? [];
  const hasNext = (query.data?.length ?? 0) > DIRECTORY_SIZE;
  const setKeyword = (value: string) => setParams(directoryParams(value), { replace: true });
  const date = new Intl.DateTimeFormat(i18n.language, { dateStyle: "medium", timeStyle: "short" });

  return <section aria-labelledby="conversation-directory" className="min-w-0 space-y-5">
    <div className="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h2 id="conversation-directory" className="text-lg font-semibold tracking-tight text-heading">{t("conversationList")}</h2>
        <p className="mt-1 text-xs text-muted">{t(keyword ? "archive.matchOrder" : "archive.recentOrder")}</p>
      </div>
      <ConversationSearch value={keyword} onSearch={setKeyword} label={t("archive.searchDirectory")} />
    </div>
    {query.isPending && <LoadingBlock label={t("common:loading")} />}
    {query.isError && <QueryError compact={!!query.data} error={query.error} retry={() => void query.refetch()} />}
    {query.isSuccess && !scopes.length && <EmptyState icon={MessagesSquare} className="rounded-xl border border-dashed border-border"
      title={t(keyword || page > 1 ? "archive.noMatches" : "noConversation")}
      action={keyword && <button className="text-sm text-accent" onClick={() => setKeyword("")}>{t("clearSearch")}</button>} />}
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
      {scopes.map(scope => {
        const next = directoryParams(keyword, page);
        next.set("scope_type", scope.scope_type);
        next.set("scope_id", scope.scope_id);
        const bodyMatch = !!keyword && !scope.scope_id.toLowerCase().includes(keyword.toLowerCase());
        if (bodyMatch) next.set("find", keyword);
        const key = JSON.stringify([scope.scope_type, scope.scope_id]);
        const Icon = scope.scope_type === "group" ? Users : MessageCircle;
        const stamp = new Date(scope.last_ts / 1e6);
        const preview = conversationPreview(scope.preview, type => t("archive.media." + type));
        return <Link key={key} to={"?" + next} state={{ conversationList: true }} onClick={() => { focusTarget.current = key; }}
          ref={element => { if (element && focusTarget.current === key) { element.focus(); focusTarget.current = ""; } }}
          className="group flex min-w-0 flex-col gap-3 rounded-xl border border-border bg-card p-4 text-left shadow-sm transition-colors hover:border-accent/60 hover:bg-elevated">
          <div className="flex items-center gap-3">
            <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-accent-subtle text-accent"><Icon size={19} /></span>
            <div className="min-w-0 flex-1">
              <span className="block text-xs text-muted">{t(`archive.scopes.${scope.scope_type}`, { defaultValue: scope.scope_type })}</span>
              <span title={scope.scope_id} className="block truncate font-semibold text-heading">{highlightText(scope.scope_id, keyword)}</span>
            </div>
            <ChevronRight size={16} className="shrink-0 text-muted group-hover:text-accent" />
          </div>
          <p className="line-clamp-2 min-h-10 text-sm leading-5 text-foreground [overflow-wrap:anywhere]">
            {highlightText(preview || t(bodyMatch ? "archive.originalMatch" : "archive.emptyContent"), keyword)}
          </p>
          <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3 text-xs text-muted">
            <span>{t(bodyMatch ? "archive.matchCount" : "messageCount", { count: scope.count })}</span>
            <time dateTime={stamp.toISOString()} className="flex items-center gap-1.5"><Clock3 size={12} />{date.format(stamp)}</time>
          </div>
        </Link>;
      })}
    </div>
    {(page > 1 || hasNext) && <nav aria-label={t("conversationList")} className="flex items-center justify-center gap-4 text-sm">
      {page > 1 && <Link className="inline-flex min-h-10 items-center gap-1 text-accent" to={"?" + directoryParams(keyword, page - 1)}><ChevronLeft size={15} />{t("common:prev")}</Link>}
      <span className="text-muted">{t("archive.page", { page })}</span>
      {hasNext && <Link className="inline-flex min-h-10 items-center gap-1 text-accent" to={"?" + directoryParams(keyword, page + 1)}>{t("common:next")}<ChevronRight size={15} /></Link>}
    </nav>}
  </section>;
}
