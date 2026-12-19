import { Select } from "@/components/ui/Select";
import { Button } from "@/components/ui/Button";
import { useCallback, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import type { MemoryRecord } from "@/lib/types";
import { memoryApi } from "@/lib/api";
import { Card } from "@/components/common/Card";
import { QueryError } from "@/components/common/AsyncState";
import { Plus, Merge } from "lucide-react";
import { MemoryRow } from "./MemoryRow";
import { MemorySearch } from "./MemorySearch";
import { memoryType, memoryTypes } from "./memoryTypes";
import { MemoryTimeline } from "./MemoryTimeline";
import { MemoryRecordPanel } from "./MemoryRecordPanel";
import { MemorySourcePage } from "@/components/common/MemoryNavigationPanel";
import { MemoryListLink } from "@/components/common/MemorySourceLink";
import { memoryRecordId } from "@/lib/memory-navigation";

const LTM_PAGE_SIZE = 50;

export function LTMPanel() {
  const [params] = useSearchParams();
  const requested = params.get("memory");
  const reference = params.get("reference");
  const { t } = useTranslation("memory");
  if (requested !== null) return <MemoryRecordPanel reference={requested} />;
  if (reference) return <Card title={t("navigation.title")} actions={<MemoryListLink />}>
    <MemorySourcePage key={reference} reference={reference} />
  </Card>;
  return <MemoryList />;
}

function MemoryList() {
  const { t } = useTranslation("memory");
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const memType = memoryType(params.get("memory_type"));
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState("");
  const isSearching = !!query;
  const [editing, setEditing] = useState<MemoryRecord>();
  const [showCreate, setShowCreate] = useState(false);
  const [newContent, setNewContent] = useState("");
  const [newType, setNewType] = useState("semantic");
  const [newImportance, setNewImportance] = useState(0.5);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [mergeContent, setMergeContent] = useState("");
  const [showMerge, setShowMerge] = useState(false);
  const list = useQuery({
    queryKey: ["ltmPaginated", page, memType],
    queryFn: ({ signal }) => memoryApi.ltm.paginated(page, LTM_PAGE_SIZE, memType, signal).then(r => r.data),
    enabled: !isSearching,
    throwOnError: false,
  });
  const search = useQuery({
    queryKey: ["ltmSearch", query],
    queryFn: ({ signal }) => memoryApi.ltm.search(query, { signal }).then(r => r.data),
    enabled: isSearching,
    throwOnError: false,
  });
  const results = isSearching ? search : list;
  const items = (isSearching ? search.data : list.data?.items) ?? [];
  const totalPages = list.data?.pages || 1;
  if (list.data && page > totalPages) setPage(totalPages);

  function filterType(value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set("memory_type", value);
    else next.delete("memory_type");
    setPage(1);
    setParams(next, { replace: true });
  }

  const refresh = () => {
    for (const key of ["ltmPaginated", "ltmSearch", "memoryTimeline", "memoryHealth"]) {
      queryClient.invalidateQueries({ queryKey: [key] });
    }
  };
  const readForEdit = useMutation({
    mutationFn: (id: number) => memoryApi.ltm.get(id).then(r => r.data),
    onSuccess: record => setEditing(record),
  });
  const deleteMutation = useMutation({
    mutationFn: ({ id, version }: { id: number; version: number }) => memoryApi.ltm.delete(id, version),
    onSuccess: (_, { id }) => {
      if (editing?.id === id) setEditing(undefined);
      setSelectedIds(previous => {
        const next = new Set(previous);
        next.delete(id);
        return next;
      });
      return queryClient.invalidateQueries({ queryKey: ["goals"] });
    },
    onSettled: refresh,
  });
  const updateMutation = useMutation({
    mutationFn: ({ id, content, importance, version }: MemoryRecord) =>
      memoryApi.ltm.update(id, content, importance, version),
    onSuccess: () => { refresh(); setEditing(undefined); },
  });
  const createMutation = useMutation({
    mutationFn: () => memoryApi.ltm.create(newContent, newType, newImportance),
    onSuccess: () => { refresh(); setShowCreate(false); setNewContent(""); },
  });
  const mergeMutation = useMutation({
    mutationFn: () => memoryApi.ltm.merge(Array.from(selectedIds), mergeContent),
    onSuccess: () => { refresh(); setSelectedIds(new Set()); setShowMerge(false); setMergeContent(""); },
  });
  const evidenceMutation = useMutation({
    mutationFn: ({ id, signal }: { id: number; signal: "confirm" | "dispute" }) =>
      memoryApi.ltm.evidence(id, signal).then((r) => r.data),
    onSuccess: refresh,
  });

  const toggleSelect = useCallback((id: number) => {
    setSelectedIds(previous => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  const busy = readForEdit.isPending || updateMutation.isPending || deleteMutation.isPending
    || mergeMutation.isPending || evidenceMutation.isPending;
  const subtitle = isSearching
    ? [t("searchResults"), search.data?.length].filter(value => value != null).join(" · ")
    : list.data ? `${t("totalMemories", { count: list.data.total })} · ${page}/${totalPages}` : undefined;

  return (
    <div className="space-y-4">
      <Card title={t("ltmTitle")} subtitle={subtitle} actions={<>
        <Select value={isSearching ? "" : memType ?? ""} aria-label={t("memoryTypeFilter")}
          disabled={isSearching} onChange={event => filterType(event.target.value)}>
          <option value="">{t("allTypes")}</option>
          {memoryTypes.map(type => <option key={type} value={type}>{t(type)}</option>)}
        </Select>
        {selectedIds.size >= 2 && (
          <Button size="sm" onClick={() => setShowMerge(true)}>
            <Merge size={14} /> {t("mergeSelected")} ({selectedIds.size})
          </Button>
        )}
        <Button size="sm" variant="primary" onClick={() => setShowCreate(!showCreate)}>
          <Plus size={14} /> {t("common:create")}
        </Button>
      </>}>
        <MemorySearch query={query} onSearch={setQuery} />
        {query && <p role="status" className="mb-3 truncate text-xs text-muted" title={query}>{t("searchAll")} · {query}</p>}

        {showMerge && selectedIds.size >= 2 && (
          <div className="mb-4 p-3 rounded-md bg-elevated border border-[var(--ok)] space-y-2">
            <p className="text-xs text-muted">{t("mergePrompt", { count: selectedIds.size })} (ID: {Array.from(selectedIds).join(", ")})</p>
            <textarea value={mergeContent} onChange={(e) => setMergeContent(e.target.value)} rows={3} placeholder={t("mergeInputPlaceholder")}
              className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm text-foreground outline-none focus:border-ring resize-y" />
            <div className="flex justify-end gap-2">
              <Button size="sm" variant="ghost" onClick={() => setShowMerge(false)}>{t("common:cancel")}</Button>
              <Button size="sm" variant="primary" onClick={() => mergeMutation.mutate()}
                disabled={busy || !mergeContent.trim()}>{t("common:merge")}</Button>
            </div>
          </div>
        )}

        {showCreate && (
          <div className="mb-4 p-3 rounded-md bg-elevated border border-accent space-y-2">
            <div className="flex flex-wrap gap-2">
              <Select value={newType} aria-label={t("memoryTypeFilter")} onChange={event => setNewType(event.target.value)}>
                {memoryTypes.filter(type => type !== "entity").map(type => <option key={type} value={type}>{t(type)}</option>)}
              </Select>
              <label className="flex items-center gap-2 text-xs text-muted">{t("importanceLabel")}
                <input type="number" step="0.01" min="0" max="1" value={newImportance}
                  onChange={event => setNewImportance(Number(event.target.value))} className="form-control w-20 px-2 py-1" />
              </label>
            </div>
            <textarea value={newContent} onChange={(e) => setNewContent(e.target.value)} rows={3} placeholder={t("memoryContent")}
              className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm text-foreground outline-none focus:border-ring resize-y" />
            <div className="flex justify-end gap-2">
              <Button size="sm" variant="ghost" onClick={() => setShowCreate(false)}>{t("common:cancel")}</Button>
              <Button size="sm" variant="primary" onClick={() => createMutation.mutate()}
                disabled={createMutation.isPending || !newContent.trim() || newImportance < 0 || newImportance > 1}>
                {t("common:create")}
              </Button>
            </div>
          </div>
        )}

        {deleteMutation.error && <QueryError compact error={deleteMutation.error} />}
        {results.isError && <QueryError compact error={results.error} retry={() => void results.refetch()} />}
        {results.isPending && <p role="status" className="text-sm text-muted">{t("common:loading")}</p>}
        {results.isSuccess && !items.length && <p className="text-sm text-muted">{t("noMemory")}</p>}
        <div key={isSearching ? `query:${query}` : `${memType}:${page}`} className="max-h-[min(62dvh,48rem)] space-y-2 overflow-y-auto">
          {items.map(item => {
            const localId = !isSearching || item.source === "memory" ? memoryRecordId(item.id) : undefined;
            const id = Number(localId);
            return <MemoryRow key={`${item.source}:${item.id}`} item={item} localId={localId}
              selected={selectedIds.has(id)} onSelect={toggleSelect} busy={busy}
              editing={editing?.id === id ? editing : undefined}
              onEdit={readForEdit.mutate} onDraft={setEditing} onSave={updateMutation.mutate}
              onDelete={deleteMutation.mutate} onEvidence={evidenceMutation.mutate} />;
          })}
        </div>

        {!isSearching && totalPages > 1 && (
          <div className="flex items-center justify-center gap-2 mt-4">
            <Button size="sm" onClick={() => setPage(page - 1)} disabled={page <= 1}>{t("common:prev")}</Button>
            <span className="text-xs text-muted">{page} / {totalPages}</span>
            <Button size="sm" onClick={() => setPage(page + 1)} disabled={page >= totalPages}>{t("common:next")}</Button>
          </div>
        )}
      </Card>
      <MemoryTimeline />
    </div>
  );
}
