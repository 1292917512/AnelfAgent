import { useTranslation } from "react-i18next";
import { memoryRecordId, memoryReferenceHref } from "@/lib/memory-navigation";
import { CitingNoteLink, MemoryRecordLink, MemorySourceLink } from "./MemorySourceLink";

/** 历史回执提供追证顺序，点击后由原件阅读器查询当前状态。 */
export function RecallEvidencePath({ provenance, reference }: { provenance: Record<string, unknown>; reference: unknown }) {
  const { t } = useTranslation("memory");
  const seed = provenance.via_memory;
  const start = typeof seed === "string" && seed.startsWith("mem:") ? memoryRecordId(seed) : undefined;
  const end = memoryRecordId(reference);
  const edges = provenance.via_relations ?? [];
  const predicates = Array.isArray(provenance.via_predicates) ? provenance.via_predicates : [];
  const note = typeof provenance.via_note === "string" && provenance.via_note ? <CitingNoteLink location={provenance.via_note} /> : null;
  if (!start || !end || start === end || !Array.isArray(edges)) return note;
  const relations: { ref: string; id: string }[] = [];
  for (const ref of edges) {
    const id = typeof ref === "string" && memoryRecordId(/^anelf-ref:relation\/(\d+)$/.exec(ref)?.[1]);
    if (!id) return note;
    relations.push({ ref, id });
  }
  return <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-xs">
    <span className="text-muted">{t("navigation.evidencePath")}</span>
    <ol aria-label={t("navigation.evidencePath")} className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
      <li><MemoryRecordLink reference={start} /></li>
      {note && <li><span aria-hidden="true">→ </span>{note}</li>}
      {relations.map(({ ref, id }, index) => <li key={index}>
        <span aria-hidden="true">→ </span><MemorySourceLink to={memoryReferenceHref(ref)}>
          {typeof predicates[index] === "string" && predicates[index] ? predicates[index] + " · " : ""}
          {t("navigation.relationId", { id })}
        </MemorySourceLink>
      </li>)}
      <li><span aria-hidden="true">→ </span><MemoryRecordLink reference={end} /></li>
    </ol>
  </div>;
}
