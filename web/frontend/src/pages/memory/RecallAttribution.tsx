import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { RecallTestItem } from "@/lib/types";
import { RecallEvidencePath } from "@/components/common/RecallEvidencePath";
import { MemoryRecordLink, MemoryTagLink, NoteSourceLink } from "@/components/common/MemorySourceLink";
import { MemoryOrigins } from "./MemoryOrigins";

export function RecallAttribution({ item }: { item: RecallTestItem }) {
  const { t } = useTranslation("memory");
  const [open, setOpen] = useState(false);
  const origins = item.provenance.origins ?? [];
  const reference = item.source === "memory" ? item.memory_ref ?? item.id : item.source === "cognee_chunk" ? item.memory_ref : undefined;
  const date = (value: number) => new Date(value * 1000).toLocaleString();
  return (
    <details className="mt-2 text-xs text-muted" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer select-none">
        {t("recall.attribution")} · {item.id}
        {item.provenance.activity_date && ` · ${item.provenance.activity_date}`}
        {item.sensitivity && item.sensitivity !== "normal" && ` · ${t("recall.private")}`}
      </summary>
      {open && <div className="mt-2 space-y-2 rounded border border-border p-2 break-words">
        <p>{t("recall.attributionHint")}</p>
        {item.timestamp ? <p>{t("recall.recordedAt", { time: date(item.timestamp) })}</p> : null}
        {reference && <p>{t("recall.original")} · <MemoryRecordLink reference={reference} /></p>}
        {item.source === "cognee_graph" && <p>{t("recall.graphInference")}</p>}
        {item.path ? <p className="font-mono"><NoteSourceLink path={item.path} line={item.start_line}>
          {item.path}{!!item.start_line && `:${item.start_line}${item.end_line ? `-${item.end_line}` : ""}`}
        </NoteSourceLink></p>
          : origins.length === 0 && <p>{t("recall.unknownOrigin")}</p>}
        {item.source === "file" && typeof item.provenance.note_heading === "string" &&
          <p><NoteSourceLink path={item.path} line={item.provenance.note_section_line}>
            {t("recall.noteHeading", { heading: item.provenance.note_heading })}
          </NoteSourceLink></p>}
        {item.source === "memory" && <RecallEvidencePath provenance={item.provenance} reference={reference} />}
        <MemoryOrigins provenance={item.provenance} />
        {item.tags.length > 0 && <div className="flex flex-wrap gap-1">
          {item.tags.map((tag) => <span key={tag} className="rounded bg-surface px-1.5 py-0.5"><MemoryTagLink tag={tag} /></span>)}
        </div>}
      </div>}
    </details>
  );
}
