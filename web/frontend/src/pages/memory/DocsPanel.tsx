import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, FileText, Trash2, Upload } from "lucide-react";
import { memoryApi } from "@/lib/api";
import type { MemoryDocument } from "@/lib/types";
import { formatSize } from "@/lib/utils";
import { MemorySourcePage } from "@/components/common/MemoryNavigationPanel";
import { ListToolbar } from "@/components/common/ListToolbar";
import { QueryError } from "@/components/common/AsyncState";
import { Button, ConfirmDialog, EmptyState, LoadingBlock, Modal } from "@/components/ui";

const ACCEPT = ".pdf,.docx,.xlsx,.pptx,.txt,.md";

export function DocsPanel() {
  const { t, i18n } = useTranslation("memory");
  const queryClient = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);
  const [filter, setFilter] = useState("");
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<MemoryDocument | null>(null);
  const query = useQuery({
    queryKey: ["memoryDocs"],
    throwOnError: false,
    queryFn: ({ signal }) => memoryApi.documents.list(signal).then(r => r.data),
  });
  const selected = query.data?.find(doc => doc.path === selectedPath);
  const invalidate = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: ["memoryDocs"] }),
    queryClient.invalidateQueries({ queryKey: ["indexStatus"] }),
    queryClient.invalidateQueries({ queryKey: ["memoryHealth"] }),
  ]);
  const upload = useMutation({
    mutationFn: async (file: File) => {
      const { data } = await memoryApi.documents.upload(file);
      if (data.error) throw new Error(data.error);
    },
    onSuccess: invalidate,
  });
  const remove = useMutation({
    mutationFn: async (path: string) => {
      const { data } = await memoryApi.documents.delete(path);
      if (data.error) throw new Error(data.error);
    },
    onSuccess: () => { setPendingDelete(null); return invalidate(); },
  });
  const needle = filter.trim().toLowerCase();
  const docs = query.data?.filter(doc => doc.name.toLowerCase().includes(needle)) ?? [];
  const date = new Intl.DateTimeFormat(i18n.language, { dateStyle: "medium", timeStyle: "short" });

  return <section className="space-y-4" aria-labelledby="document-directory">
    <h2 id="document-directory" className="text-lg font-semibold tracking-tight text-heading">{t("docs.title")}</h2>
    <ListToolbar search={filter} onSearch={setFilter} count={query.data && docs.length}>
      <Button variant="primary" size="sm" loading={upload.isPending} onClick={() => inputRef.current?.click()}>
        {!upload.isPending && <Upload size={15} />}{t(upload.isPending ? "docs.uploading" : "docs.upload")}
      </Button>
    </ListToolbar>
    <input ref={inputRef} type="file" accept={ACCEPT} className="hidden" onChange={event => {
      const file = event.target.files?.[0];
      if (file) upload.mutate(file);
      event.target.value = "";
    }} />
    {upload.isError && <QueryError compact title={t("common:requestFailed")} error={upload.error} />}
    {query.isPending && <LoadingBlock label={t("common:loading")} />}
    {query.isError && <QueryError error={query.error} retry={() => void query.refetch()} />}
    {query.isSuccess && !docs.length && <EmptyState icon={FileText} title={t(needle ? "docs.noMatches" : "docs.empty")} />}
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
      {docs.map(doc => <article key={doc.path} className="flex min-w-0 flex-col rounded-xl border border-border bg-card shadow-sm hover:border-accent/60">
        <button className="flex flex-1 items-start gap-3 rounded-t-xl p-4 text-left hover:bg-elevated" onClick={() => setSelectedPath(doc.path)}>
          <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-accent-subtle text-accent"><FileText size={19} /></span>
          <span className="min-w-0 flex-1">
            <span className="line-clamp-2 font-semibold text-heading [overflow-wrap:anywhere]">{doc.name}</span>
            <span className="mt-1 block text-xs text-muted">{formatSize(doc.size)} · {t("docs.chunks", { count: doc.chunks })}</span>
            {doc.stale && <span className="mt-1 block text-xs text-warn">{t("docs.stale")}</span>}
          </span>
          <ChevronRight size={16} className="mt-1 shrink-0 text-muted" />
        </button>
        <div className="mx-4 flex items-center justify-between gap-2 border-t border-border py-1.5">
          <time className="text-xs text-muted" dateTime={new Date(doc.indexed_at * 1000).toISOString()}>{date.format(doc.indexed_at * 1000)}</time>
          <Button size="icon" variant="ghost" className="hover:text-danger" aria-label={t("docs.deleteNamed", { name: doc.name })}
            onClick={() => { remove.reset(); setPendingDelete(doc); }}><Trash2 size={14} /></Button>
        </div>
      </article>)}
    </div>
    <Modal open={!!selected} title={selected?.name} onClose={() => setSelectedPath(null)} width="max-w-xl" placement="right">
      {selected && <div className="space-y-3">
        <p className="text-sm text-muted">{formatSize(selected.size)} · {t("docs.chunks", { count: selected.chunks })} · {date.format(selected.indexed_at * 1000)}</p>
        {selected.stale && <p role="status" className="text-sm text-warn">{t("docs.staleHelp")}</p>}
        {selected.reference ? <MemorySourcePage key={selected.reference} reference={selected.reference} />
          : <p className="break-all font-mono text-xs text-muted">{selected.path}</p>}
      </div>}
    </Modal>
    <ConfirmDialog open={!!pendingDelete} onClose={() => setPendingDelete(null)} danger loading={remove.isPending}
      onConfirm={() => { if (pendingDelete) remove.mutate(pendingDelete.path); }}
      title={t("docs.deleteTitle")} confirmText={t("common:delete")} message={<>
        <p>{t("docs.deleteConfirm", { name: pendingDelete?.name ?? "" })}</p>
        {remove.isError && <QueryError compact error={remove.error} title={t("common:requestFailed")} />}
      </>} />
  </section>;
}
