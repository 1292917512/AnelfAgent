import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Merge, X } from "lucide-react";
import { QueryError } from "@/components/common/AsyncState";
import { Button } from "@/components/ui/Button";
import { memoryApi } from "@/lib/api";
import type { MergeCandidate } from "@/lib/types";
import type { useMemoryMerge } from "./useMemoryMerge";

type MemoryMerge = ReturnType<typeof useMemoryMerge>;

function UpdatedSource({ item, accept }: { item: MergeCandidate; accept: MemoryMerge["accept"] }) {
  const { t } = useTranslation("memory");
  const latest = useQuery({
    queryKey: ["mergeSource", item.id, item.version],
    queryFn: () => memoryApi.ltm.source(String(item.id)).then(response => response.data),
    retry: false, throwOnError: false,
  });
  if (latest.isPending) return <p role="status">{t("common:loading")}</p>;
  if (latest.isError) return <QueryError error={latest.error} compact retry={() => void latest.refetch()} />;
  const record = latest.data;
  if (record.status !== "active" || !record.version || record.merge_blocked || record.reference !== "mem:" + item.id) {
    return <p className="text-danger">{t("mergeUnavailable")}</p>;
  }
  const { version, content } = record;
  return <div className="mt-2 space-y-2 border-t border-border pt-2">
    <p className="whitespace-pre-wrap break-words text-foreground">{content}</p>
    <Button size="sm" onClick={() => accept({ id: item.id, version, content })}>
      {t("mergeUseVersion", { version })}
    </Button>
  </div>;
}

export function MemoryMergePanel({ merge, busy }: { merge: MemoryMerge; busy: boolean }) {
  const { t } = useTranslation("memory");
  const { selected, changed, content } = merge;
  const count = selected.size;
  return (
    <section className="mb-4 space-y-3 rounded-xl border border-accent/40 bg-accent-subtle p-3">
      <h3 className="flex items-center gap-2 text-sm font-medium text-heading">
        <Merge size={15} />{count < 2 ? t("mergeMinimum") : t("mergePrompt", { count })}
      </h3>
      {changed.size > 0 && <p className="text-sm text-danger" role="alert">{t("mergeConflict")}</p>}
      <ul className="max-h-[min(28dvh,18rem)] space-y-1.5 overflow-y-auto">
        {Array.from(selected.values(), item => (
          <li key={item.id} className="rounded-lg border border-border bg-card px-3 py-2 text-xs">
            <div className="flex items-start gap-2">
              <span className="shrink-0 font-medium tabular-nums text-accent">#{item.id} · v{item.version}</span>
              <p className={changed.has(item.id) ? "min-w-0 flex-1 break-words text-muted" : "flex-1 truncate text-muted"}
                title={item.content}>{item.content}</p>
              <Button size="icon" variant="ghost" disabled={busy} aria-label={t("mergeRemove", { id: item.id })}
                onClick={() => merge.remove(item.id)}><X size={14} /></Button>
            </div>
            {changed.has(item.id) && <UpdatedSource item={item} accept={merge.accept} />}
          </li>
        ))}
      </ul>
      <textarea value={content} disabled={busy} onChange={event => merge.setContent(event.target.value)}
        rows={3} aria-label={t("mergeInputPlaceholder")} placeholder={t("mergeInputPlaceholder")}
        className="form-control w-full resize-y px-3 py-2 text-sm" />
      {merge.error && <QueryError compact title={t("mergeFailed")} error={merge.error} />}
      <div className="flex justify-end gap-2">
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => merge.setOpen(false)}>{t("common:cancel")}</Button>
        <Button size="sm" variant="primary" onClick={merge.submit}
          disabled={busy || changed.size > 0 || count < 2 || !content.trim()}>{t("common:merge")}</Button>
      </div>
    </section>
  );
}
