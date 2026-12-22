import { useQuery } from "@tanstack/react-query";
import { isApiConflict } from "@/lib/api/client";
import { Save } from "lucide-react";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { Button } from "@/components/ui/Button";
import { memoryApi } from "@/lib/api";
import type { MemoryEdit } from "@/lib/types";
import type { EditDispatch } from "./useMemoryEdits";
import { RevisionReview } from "./RevisionReview";

interface EditorProps {
  draft: MemoryEdit;
  busy: boolean;
  onDraft: EditDispatch;
  onSave: (draft: MemoryEdit) => void;
}

function Conflict({ draft: { base }, onDraft, busy }: Omit<EditorProps, "onSave">) {
  const { t } = useTranslation("memory");
  const latest = useQuery({
    queryKey: ["memoryEdit", base.id, base.version],
    queryFn: ({ signal }) => memoryApi.ltm.get(base.id, signal).then(r => r.data),
    retry: false, gcTime: 0, throwOnError: false,
  });
  if (latest.isPending) return <p role="status" className="text-xs text-muted">{t("common:loading")}</p>;
  if (latest.isError) return <QueryError compact error={latest.error} retry={() => void latest.refetch()} />;
  const record = latest.data;
  return <RevisionReview message={t("editConflict")} content={record.content} disabled={busy}
    label={t("editKeepChanges", { version: record.version })}
    onAccept={() => onDraft({ type: "rebase", record })}>
    <div className="flex flex-wrap gap-x-3 text-xs text-muted tabular-nums">
      <span>{t("recall.recordVersion", { version: record.version })}</span>
      <span>{t("importanceLabel")} {record.importance}</span>
    </div>
  </RevisionReview>;
}

export function MemoryEditor({ draft, busy, onDraft, onSave }: EditorProps) {
  const { t } = useTranslation("memory");
  const { base: { id }, content, importance, error } = draft;
  const conflict = isApiConflict(error);
  return (
    <div className="my-2 space-y-2">
      <textarea aria-label={t("editMemoryContent")} value={content}
        onChange={e => onDraft({ type: "change", id, value: { content: e.target.value } })}
        rows={3} className="form-control w-full resize-y px-3 py-2" />
      {conflict ? <Conflict draft={draft} busy={busy} onDraft={onDraft} />
        : !!error && <QueryError compact title={t("editSaveFailed")} error={error} />}
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2 text-xs text-muted">{t("importanceLabel")}
          <input type="number" step="0.01" min="0" max="1" value={importance}
            onChange={e => onDraft({ type: "change", id, value: { importance: Number(e.target.value) } })}
            className="form-control w-20 px-2 py-1" />
        </label>
        <Button variant="primary" size="sm" className="ml-auto"
          disabled={busy || conflict || !content.trim() || importance < 0 || importance > 1}
          onClick={() => onSave(draft)}>
          <Save size={14} /> {t("common:save")}
        </Button>
      </div>
    </div>
  );
}
