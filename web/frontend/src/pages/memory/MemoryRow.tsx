import { memo } from "react";
import { Check, Pencil, Save, ThumbsDown, Trash2, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { MemoryRecordLink, MemoryTagLink } from "@/components/common/MemorySourceLink";
import { Button } from "@/components/ui/Button";
import type { MemoryListItem, MemoryRecord, MemorySearchHit, MergeCandidate } from "@/lib/types";
import { cn } from "@/lib/utils";
import { memoryType, typeColor } from "./memoryTypes";

type Revision = { id: number; version: number };

interface RowProps {
  item: MemoryListItem | MemorySearchHit;
  localId?: string;
  selected: boolean;
  editing?: MemoryRecord;
  busy: boolean;
  onSelect: (candidate: MergeCandidate) => void;
  onEdit: (id: number) => void;
  onDraft: (record?: MemoryRecord) => void;
  onSave: (record: MemoryRecord) => void;
  onDelete: (revision: Revision) => void;
  onEvidence: (input: { id: number; signal: "confirm" | "dispute" }) => void;
}

export const MemoryRow = memo(function MemoryRow({
  item, localId, selected, editing, busy, onSelect, onEdit, onDraft, onSave, onDelete, onEvidence,
}: RowProps) {
  const { t } = useTranslation("memory");
  const id = Number(localId);
  const editable = Number.isSafeInteger(id);
  const version = Number(item.version);
  const rawType = "type" in item ? item.type : item.memory_type;
  const type = memoryType(rawType);
  const reflection = editable && item.tags?.includes("type:reflection");
  const disabled = busy || !editable;
  const content = "content" in item ? item.content : item.snippet;
  const blocked = !editable || !Number.isSafeInteger(version) || version < 1 || item.merge_blocked
    || type === "permanent" || type === "entity";

  return (
    <article className={cn("min-w-0 rounded-xl border p-3 transition-colors",
      selected ? "border-accent bg-accent-subtle" : "border-border bg-elevated hover:border-border-strong")}>
      <div className="flex flex-wrap items-center justify-between gap-1">
        <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted">
          <input type="checkbox" className="size-4 accent-accent disabled:opacity-40" disabled={busy || (blocked && !selected)}
            checked={selected} aria-label={t("selectMemory", { id: localId ?? item.id })}
            title={blocked ? t("mergeBlocked") : undefined} onChange={() => onSelect({ id, version, content })} />
          {rawType && <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
            {type && <span aria-hidden className={cn("size-2 rounded-full", typeColor[type])} />}
            {type ? t(type) : rawType}
          </span>}
          <span className="min-w-0 break-all tabular-nums">{localId
            ? <MemoryRecordLink reference={localId}>#{localId}</MemoryRecordLink>
            : `#${item.id}`}</span>
          {blocked && editable && <span title={t("mergeBlocked")}>{t("cannotMerge")}</span>}
        </div>
        <div className="ml-auto flex items-center">
          {reflection && <>
            <Button size="icon" variant="ghost" title={t("confirmEvidence")} disabled={busy}
              className="hover:text-ok" onClick={() => onEvidence({ id, signal: "confirm" })}><Check size={16} /></Button>
            <Button size="icon" variant="ghost" title={t("disputeEvidence")} disabled={busy}
              className="hover:text-danger" onClick={() => onEvidence({ id, signal: "dispute" })}><ThumbsDown size={16} /></Button>
          </>}
          <Button size="icon" variant="ghost" title={t(editing ? "common:cancel" : "common:edit")}
            disabled={disabled || type === "entity"} onClick={() => editing ? onDraft() : onEdit(id)}>
            {editing ? <X size={15} /> : <Pencil size={15} />}
          </Button>
          <Button size="icon" variant="ghost" title={t("common:delete")} className="hover:text-danger"
            disabled={disabled || !Number.isSafeInteger(version) || version < 1}
            onClick={() => onDelete({ id, version })}><Trash2 size={15} /></Button>
        </div>
      </div>
      {editing ? <MemoryEditor record={editing} busy={busy} onDraft={onDraft} onSave={onSave} /> : (
        <p className="my-1.5 whitespace-pre-wrap text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
          {content}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted tabular-nums">
        {"importance" in item && item.importance != null && <span>{t("importanceLabel")} {item.importance}</span>}
        {"score" in item && item.score != null && <span>{t("searchScore")} {item.score}</span>}
        {"access_count" in item && item.access_count > 0 && <span>{t("accessLabel")} {item.access_count}</span>}
        {item.source && <span className="break-all">{item.source}</span>}
        {item.tags?.map(tag => <span key={tag} className="min-w-0 break-words"><MemoryTagLink tag={tag} /></span>)}
      </div>
    </article>
  );
});

function MemoryEditor({ record, busy, onDraft, onSave }: Pick<RowProps, "busy" | "onDraft" | "onSave"> & { record: MemoryRecord }) {
  const { t } = useTranslation("memory");
  const { content, importance } = record;
  return (
    <div className="my-2 space-y-2">
      <textarea aria-label={t("editMemoryContent")} value={content} onChange={e => onDraft({ ...record, content: e.target.value })}
        rows={3} className="form-control w-full resize-y px-3 py-2" />
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2 text-xs text-muted">{t("importanceLabel")}
          <input type="number" step="0.01" min="0" max="1" value={importance} onChange={e => onDraft({ ...record, importance: Number(e.target.value) })}
            className="form-control w-20 px-2 py-1" />
        </label>
        <Button variant="primary" size="sm" className="ml-auto"
          disabled={busy || !content.trim() || importance < 0 || importance > 1}
          onClick={() => onSave(record)}>
          <Save size={14} /> {t("common:save")}
        </Button>
      </div>
    </div>
  );
}
