import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { ChevronUp, MessagesSquare } from "lucide-react";
import { Button, EmptyState, LoadingBlock, Modal } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { memoryApi } from "@/lib/api";
import { ConversationMessage } from "./ConversationMessage";
import { participantNames } from "./content";

const PAGE_SIZE = 40;
type Cursor = { before_id: number; before_ts_ns: string };

function midnight(date: string, nextDay = false): number | undefined {
  if (!date) return undefined;
  const day = new Date(`${date}T00:00:00`);
  if (nextDay) day.setDate(day.getDate() + 1);
  return day.getTime() / 1000;
}

export function ConversationTimeline({ scopeType, scopeId, keyword, from, to, onDelete }: {
  scopeType: string; scopeId: string; keyword: string; from: string; to: string; onDelete: (id: number) => void;
}) {
  const { t, i18n } = useTranslation("memory");
  const [contextId, setContextId] = useState<number | null>(null);
  const since = midnight(from);
  const until = midnight(to, true);
  const valid = (since === undefined || Number.isFinite(since)) && (until === undefined || Number.isFinite(until))
    && (since === undefined || until === undefined || since < until);
  const query = useInfiniteQuery({
    queryKey: ["convMessages", scopeType, scopeId, keyword, from, to],
    throwOnError: false,
    enabled: valid,
    initialPageParam: null as Cursor | null,
    queryFn: async ({ pageParam, signal }) => {
      const { data } = await memoryApi.conv.messages(scopeType, scopeId, {
        q: keyword || undefined, limit: PAGE_SIZE + 1, ts_from: since, ts_until: until, ...pageParam,
      }, signal);
      const messages = data.slice(-PAGE_SIZE);
      const oldest = messages[0];
      return { messages, earlier: oldest && data.length > PAGE_SIZE ? { before_id: oldest.id, before_ts_ns: oldest.cursor_ts } : undefined };
    },
    getNextPageParam: page => page.earlier,
  });
  const messages = useMemo(() => query.data?.pages.slice().reverse().flatMap(page => page.messages) ?? [], [query.data]);
  const participants = useMemo(() => participantNames(messages), [messages]);
  const viewport = useRef<HTMLDivElement>(null);
  const positioned = useRef(false);
  const anchor = useRef<{ element: HTMLElement; top: number } | null>(null);
  useLayoutEffect(() => {
    const el = viewport.current;
    if (!el || !messages.length) return;
    if (!positioned.current) {
      el.scrollTop = el.scrollHeight;
      positioned.current = true;
    } else if (anchor.current?.element.isConnected) {
      el.scrollTop += anchor.current.element.getBoundingClientRect().top - anchor.current.top;
    }
    anchor.current = null;
  }, [messages]);
  const loadEarlier = () => {
    const first = viewport.current?.querySelector<HTMLElement>("article");
    if (first) anchor.current = { element: first, top: first.getBoundingClientRect().top };
    void query.fetchNextPage({ cancelRefetch: false });
  };
  const date = useMemo(() => new Intl.DateTimeFormat(i18n.language, { dateStyle: "long" }), [i18n.language]);
  const time = useMemo(() => new Intl.DateTimeFormat(i18n.language, { timeStyle: "short" }), [i18n.language]);
  if (!valid) return <EmptyState title={t("archive.invalidDates")} />;
  return <div ref={viewport} tabIndex={0} role="region" aria-label={t("messageRecord")}
    className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-1 py-2 outline-offset-[-3px] [overflow-anchor:none] sm:px-3 md:px-6">
    <div className="mx-auto max-w-4xl">
      {query.isPending && <LoadingBlock label={t("common:loading")} />}
      {query.isError && <QueryError compact={!!messages.length} error={query.error}
        retry={query.isFetchNextPageError ? loadEarlier : () => void query.refetch()} />}
      {query.hasNextPage && !query.isFetchNextPageError && <div className="text-center">
        <Button size="sm" loading={query.isFetchingNextPage} onClick={loadEarlier}><ChevronUp size={15} />{t("loadEarlier")}</Button>
      </div>}
      {query.isSuccess && !messages.length && <EmptyState icon={MessagesSquare} title={t(keyword || from || to ? "noMessagesInRange" : "archive.emptyThread")} />}
      {messages.map((message, index) => {
        const stamp = new Date(message.ts_ns / 1e6);
        const day = date.format(stamp);
        const previous = messages[index - 1];
        const firstOfDay = !previous || date.format(previous.ts_ns / 1e6) !== day;
        return <div key={message.id} data-history-message={message.id} className={firstOfDay ? undefined : "border-t border-border/60"}>
          {firstOfDay && <div className="flex items-center gap-3 py-2 text-xs text-muted"><span className="h-px flex-1 bg-border" />{day}<span className="h-px flex-1 bg-border" /></div>}
          <ConversationMessage message={message} clock={time.format(stamp)} onDelete={onDelete}
            participants={message.content.includes("[at_uid:") ? participants : undefined}
            onContext={keyword ? setContextId : undefined} keyword={keyword} />
        </div>;
      })}
    </div>
    <Modal open={contextId !== null} title={t("archive.context")} onClose={() => setContextId(null)} width="max-w-2xl">
      {contextId !== null && <ConversationContext scopeType={scopeType} scopeId={scopeId} rowId={contextId} keyword={keyword} />}
    </Modal>
  </div>;
}

function ConversationContext({ scopeType, scopeId, rowId, keyword }: {
  scopeType: string; scopeId: string; rowId: number; keyword: string;
}) {
  const { t, i18n } = useTranslation("memory");
  const query = useQuery({
    queryKey: ["convMessages", scopeType, scopeId, "context", rowId],
    throwOnError: false,
    queryFn: ({ signal }) => memoryApi.conv.context(scopeType, scopeId, rowId, signal).then(r => r.data),
  });
  if (query.isPending) return <LoadingBlock label={t("common:loading")} />;
  if (query.isError) return <QueryError error={query.error} retry={() => void query.refetch()} />;
  if (!query.data.length) return <EmptyState title={t("archive.contextMissing")} />;
  const clock = new Intl.DateTimeFormat(i18n.language, { dateStyle: "medium", timeStyle: "short" });
  const participants = participantNames(query.data);
  return <div className="space-y-1">{query.data.map(message => <ConversationMessage key={message.id}
    message={message} participants={participants} keyword={keyword} clock={clock.format(message.ts_ns / 1e6)} selected={message.id === rowId} />)}</div>;
}
