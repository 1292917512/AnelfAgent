import { useTranslation } from "react-i18next";
import type { MemoryProvenance } from "@/lib/types";
import { NoteSourceLink } from "@/components/common/MemorySourceLink";

export function MemoryOrigins({ provenance }: { provenance: MemoryProvenance }) {
  const { t } = useTranslation("memory");
  const origins = provenance.origins ?? [];
  const date = (ts: number) => new Date(ts * 1000).toLocaleString();
  return <>{origins.map((origin, index) => (
    <div key={index} className="space-y-1 border-l border-border pl-2">
      <p>{t(origin.kind === "event_note" ? "recall.eventNote" : origin.kind === "conversation_summary" ? "recall.conversationSummary" : "recall.agentNote")}</p>
      <p className="font-mono">{origin.file_path ? <NoteSourceLink path={origin.file_path}>
        {origin.file_path}{origin.part !== undefined && ` §${origin.part}`}
      </NoteSourceLink> : origin.scope}</p>
      {origin.quote && <blockquote>{origin.quote}</blockquote>}
      {origin.started_at ? <p>{date(origin.started_at)}
        {origin.ended_at && origin.ended_at !== origin.started_at ? ` — ${date(origin.ended_at)}` : ""}</p> : null}
      {origin.message_ids?.length ? <p>{t("recall.materialMessages", { ids: origin.message_ids.join(", ") })}</p> : null}
    </div>
  ))}
    {(provenance.origin_count ?? 0) > origins.length && <p>{t("recall.moreOrigins", { count: provenance.origin_count })}</p>}
  </>;
}
