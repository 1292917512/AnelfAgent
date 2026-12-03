import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { NoteSourceLink } from "@/components/common/MemorySourceLink";
import { memoryApi } from "@/lib/api";
import type { NavigationResource } from "@/lib/types";

type Location = { reference: string; offset: number };

function label(reference: string) {
  try { return decodeURIComponent(reference.replace(/^anelf-ref:/, "")); }
  catch { return reference; }
}

function preview(source?: NavigationResource | null) {
  return source?.title || source?.label || source?.name || source?.content || source?.description || source?.excerpt;
}

export function MemoryNavigationPanel({ reference, chatId }: { reference: string; chatId?: string }) {
  const { t } = useTranslation("memory");
  const [open, setOpen] = useState(false);
  return <details className="rounded-md border border-border p-3 text-sm"
    onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer font-medium text-heading">{t("navigation.title")}</summary>
    {open && <MemorySourcePage key={reference} reference={reference} chatId={chatId} />}
  </details>;
}

export function MemorySourcePage({ reference, chatId }: { reference: string; chatId?: string }) {
  const { t } = useTranslation("memory");
  const [trail, setTrail] = useState<Location[]>([{ reference, offset: 0 }]);
  const here = trail[trail.length - 1] ?? { reference, offset: 0 };
  const query = useQuery({
    queryKey: ["memoryNavigation", chatId ?? null, here.reference, here.offset],
    queryFn: ({ signal }) => memoryApi.navigate(here.reference, here.offset, chatId, signal).then(r => r.data),
    gcTime: 0, retry: false, throwOnError: false,
  });
  const link = (target: string, text = label(target)) =>
    <button type="button" className="break-all text-left text-accent hover:underline"
      onClick={() => setTrail(v => [...v, { reference: target, offset: 0 }])}>{text}</button>;
  const page = (offset: number) => setTrail(v => [...v.slice(0, -1), { ...here, offset }]);
  const data = query.data?.status === "available" ? query.data : undefined;
  const source = data?.resource;
  const next = data?.next_offset;
  const hasEdges = data && Boolean(data.citations.length || data.sources?.length || data.relations?.length
    || data.linked_from?.length || data.linked_to?.length || data.tags?.length || data.cited_by?.length || data.members?.length);
  return <div className="mt-3 space-y-2 text-sm">
    <div className="flex flex-wrap items-center gap-2">
      {trail.length > 1 && <Button size="sm" onClick={() => setTrail(v => v.slice(0, -1))}>{t("navigation.back")}</Button>}
      <span className="break-all text-xs text-muted">{label(here.reference)}</span>
    </div>
    {query.isPending && <p role="status">{t("common:loading")}</p>}
    {query.isError && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
    {query.data?.status === "unavailable" && <p>{t("navigation.unavailable")}</p>}
    {data && source && <>
      {preview(source) && <p className="whitespace-pre-wrap break-words">{preview(source)}</p>}
      {source.excerpt && source.excerpt !== preview(source) && <p className="whitespace-pre-wrap break-words">{source.excerpt}</p>}
      {source.note && <p className="whitespace-pre-wrap break-words">{source.note}</p>}
      {(source.scope || source.role || source.status || source.state || source.coverage) &&
        <p className="text-xs text-muted">{[source.scope, source.role, source.status, source.state, source.coverage].filter(Boolean).join(" · ")}</p>}
      {source.path && <NoteSourceLink path={source.path}>{t("navigation.open")}</NoteSourceLink>}
      {source.subject && source.object && <div>{link(source.subject)} · {source.predicate} · {link(source.object)}
        {" · "}{source.verification === "verified" && source.source_current === false ? t("navigation.sourceChanged") : source.verification} {source.source && link(source.source)}{source.evidence && <p>{source.evidence}</p>}</div>}
      {(["incoming", "outgoing"] as const).map(direction => {
        const citations = data.citations.filter(row => row.direction === direction);
        const refs = direction === "incoming" ? [...(data.linked_from ?? []), ...(data.cited_by ?? [])] : (data.linked_to ?? []);
        return (citations.length || refs.length) ? <section key={direction}>
          <h4 className="text-xs text-muted">{t(`navigation.${direction}`)}</h4>
          <ul>{citations.map(row => <li key={JSON.stringify([row.path, row.line, row.target])}>
            <NoteSourceLink path={row.path} line={row.line}>{row.path}:{row.line} {row.heading}</NoteSourceLink>
            {direction === "outgoing" && <> · {link(row.target, preview(row.resource)?.slice(0, 90) || label(row.target))}</>}
          </li>)}{refs.map(ref => <li key={ref}>{link(ref)}</li>)}</ul>
        </section> : null;
      })}
      {(["tags", "members"] as const).map(key => data[key]?.length ? <section key={key}>
        <h4 className="text-xs text-muted">{t(`navigation.${key}`)}</h4>
        <div className="flex flex-wrap gap-2">{data[key].map(ref => <span key={ref}>{link(ref)}</span>)}</div>
      </section> : null)}
      {!!data.sources?.length && <section><h4 className="text-xs text-muted">{t("navigation.sources")}</h4>
        <ul>{data.sources.map(s => <li key={s.reference}>{s.status === "available"
          ? link(s.reference, preview(s.resource)?.slice(0, 90) || label(s.reference))
          : <span>{label(s.reference)} · {t("navigation.unavailable")}</span>}</li>)}</ul></section>}
      {!!data.relations?.length && <section><h4 className="text-xs text-muted">{t("navigation.relations")}</h4>
        <ul>{data.relations.map(e => <li key={e.reference}>{link(e.reference,
          `${label(e.subject)} · ${e.predicate} · ${label(e.object)} (${e.verification === "verified" && e.source_current === false ? t("navigation.sourceChanged") : e.verification})`)} {e.source && link(e.source)}</li>)}</ul></section>}
      {data.coverage === "partial" ? <p role="status" className="text-xs text-muted">{t("navigation.partial")}</p>
        : !hasEdges && <p className="text-xs text-muted">{t("navigation.empty")}</p>}
      <div className="flex gap-2">
        {here.offset > 0 && <Button size="sm" onClick={() => page(Math.max(0, here.offset - 8))}>{t("navigation.earlier")}</Button>}
        {next != null && <Button size="sm" onClick={() => page(next)}>{t("navigation.next")}</Button>}
      </div>
    </>}
  </div>;
}
