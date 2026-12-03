import { skipToken, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { Card } from "@/components/common/Card";
import { QueryError } from "@/components/common/AsyncState";
import { memoryApi } from "@/lib/api";
import { memoryRecordId } from "@/lib/memory-navigation";
import type { MemorySource } from "@/lib/types";
import { MemoryRecordLink, NoteSourceLink } from "@/components/common/MemorySourceLink";
import { MemoryNavigationPanel } from "@/components/common/MemoryNavigationPanel";
import { MemoryTimeline } from "./MemoryTimeline";
import { MemoryOrigins } from "./MemoryOrigins";

function SourceContent({ source }: { source: MemorySource }) {
  const { t } = useTranslation("memory");
  if (source.status === "merged") return <p className="text-sm text-muted">{t("recall.unresolvedMerge")}</p>;
  if (source.status === "tombstone") return <div className="space-y-2 text-sm text-muted">
    <p>{t("recall.purged")}</p>
    {source.gist_withheld ? <p>{t("recall.gistWithheld")}</p> : source.gist && <p>{source.gist}</p>}
    {source.redirect_ref && <MemoryRecordLink reference={source.redirect_ref} />}
  </div>;
  return <div className="space-y-3">
    {source.status === "archived" && <p className="text-sm text-muted">{t("recall.restorable")}</p>}
    <p className="whitespace-pre-wrap break-words text-sm text-heading">{source.content}</p>
    <div className="flex flex-wrap gap-2 text-xs text-muted">
      {source.version !== undefined && <span>{t("recall.recordVersion", { version: source.version })}</span>}
      {source.sensitivity !== "normal" && <span>{t("recall.private")}</span>}
      {source.provenance.activity_date && <span>{t("recall.eventDate", { date: source.provenance.activity_date })}</span>}
      {source.timestamp > 0 && <span>{t("recall.recordedAt", { time: new Date(source.timestamp * 1000).toLocaleString() })}</span>}
      {source.tags.map(tag => <span key={tag} className="rounded bg-elevated px-1.5">{tag}</span>)}
    </div>
    {Boolean(source.citing_notes?.length || source.linked_from?.length) && <div className="space-y-1 text-xs">
      <h3 className="font-medium text-heading">{t("recall.citedBy")}</h3>
      <ul className="space-y-1">
        {source.citing_notes?.map(note => <li key={note.path + ":" + note.line}>
          <NoteSourceLink path={note.path} line={note.line}>{note.path}:{note.line} {note.heading}</NoteSourceLink>
        </li>)}
        {source.linked_from?.map(ref => <li key={ref}><MemoryRecordLink reference={ref} /></li>)}
      </ul>
    </div>}
    <div className="space-y-2 text-xs text-muted"><MemoryOrigins provenance={source.provenance} /></div>
  </div>;
}

export function MemoryRecordPanel({ reference }: { reference: string }) {
  const { t } = useTranslation("memory");
  const id = memoryRecordId(reference);
  const query = useQuery({
    queryKey: ["memoryRecord", id],
    queryFn: id ? () => memoryApi.ltm.source(id).then(r => r.data) : skipToken,
    retry: false, gcTime: 0, throwOnError: false,
  });
  const current = query.data && "reference" in query.data ? memoryRecordId(query.data.reference) : undefined;
  return <div className="space-y-4">
    <Card title={id ? t("recall.currentRecord", { id }) : t("recall.invalidRecord")} actions={
      <Link className="text-xs text-accent hover:underline" to="/memory?tab=ltm">{t("recall.recordList")}</Link>
    }>
      {id && (query.isError ? <QueryError compact error={query.error} retry={() => void query.refetch()} />
        : query.isPending ? <p role="status" className="text-sm text-muted">{t("common:loading")}</p>
        : <>
          {current && current !== id && <p className="mb-2 text-sm text-muted">{t("recall.redirected", { from: id, to: current })}</p>}
          <SourceContent source={query.data} />
        </>)}
    </Card>
    {current && query.data?.status === "active" && <MemoryNavigationPanel key={current} reference={`mem:${current}`} />}
    {current && query.isSuccess && query.data.status !== "tombstone" && <MemoryTimeline memoryId={current} />}
  </div>;
}
