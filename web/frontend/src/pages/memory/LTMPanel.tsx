import { Select } from "@/components/ui/Select";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { memoryApi } from "@/lib/api";
import { Card } from "@/components/common/Card";
import { QueryError } from "@/components/common/AsyncState";
import { cn } from "@/lib/utils";
import { Trash2, Save, Plus, Pencil, X, Search, Merge, Check, ThumbsDown } from "lucide-react";
import { MemoryTimeline } from "./MemoryTimeline";
import { MemoryRecordPanel } from "./MemoryRecordPanel";
import { MemorySourcePage } from "@/components/common/MemoryNavigationPanel";
import { MemoryListLink, MemoryRecordLink, MemoryTagLink } from "@/components/common/MemorySourceLink";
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
  const [memType, setMemType] = useState("");
  const [page, setPage] = useState(1);
  const [searchQuery, setSearchQuery] = useState("");
  const [isSearching, setIsSearching] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editContent, setEditContent] = useState("");
  const [editImportance, setEditImportance] = useState(0.5);
  const [editVersion, setEditVersion] = useState(0);
  const [showCreate, setShowCreate] = useState(false);
  const [newContent, setNewContent] = useState("");
  const [newType, setNewType] = useState("semantic");
  const [newImportance, setNewImportance] = useState(0.5);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [mergeContent, setMergeContent] = useState("");
  const [showMerge, setShowMerge] = useState(false);
  const { data: paginated } = useQuery({
    queryKey: ["ltmPaginated", page, memType],
    queryFn: () => memoryApi.ltm.paginated(page, LTM_PAGE_SIZE, memType || undefined).then((r) => r.data),
    enabled: !isSearching,
  });

  const { data: searchResults } = useQuery({
    queryKey: ["ltmSearch", searchQuery],
    queryFn: () => memoryApi.ltm.search(searchQuery).then((r) => r.data),
    enabled: isSearching && searchQuery.length > 0,
  });

  const items: Record<string, unknown>[] = isSearching ? (searchResults || []) : (paginated?.items || []);
  const totalPages = paginated?.pages || 1;

  const refresh = () => {
    for (const key of ["ltmPaginated", "ltmSearch", "memoryTimeline"]) {
      queryClient.invalidateQueries({ queryKey: [key] });
    }
  };
  const deleteMutation = useMutation({
    mutationFn: ({ id, version }: { id: number; version: number }) => memoryApi.ltm.delete(id, version),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["goals"] }),
    onSettled: refresh,
  });
  const updateMutation = useMutation({
    mutationFn: ({ id, content, importance }: { id: number; content: string; importance: number }) => memoryApi.ltm.update(id, content, importance, editVersion),
    onSuccess: () => { refresh(); setEditingId(null); },
  });
  const readForEdit = useMutation({
    mutationFn: (id: number) => memoryApi.ltm.get(id),
    onSuccess: ({ data }) => { setEditingId(data.id); setEditContent(data.content); setEditImportance(data.importance); setEditVersion(data.version); },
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

  const toggleSelect = (id: number) => {
    const next = new Set(selectedIds);
    if (next.has(id)) next.delete(id); else next.add(id);
    setSelectedIds(next);
  };

  const handleSearch = () => {
    if (searchQuery.trim()) { setIsSearching(true); } else { setIsSearching(false); }
  };

  return (
    <div className="space-y-4">
      <Card title={t("ltmTitle")} subtitle={isSearching ? `${t("searchResults")}: ${items.length}` : `${paginated?.total || 0} · ${page}/${totalPages} ${t("pages")}`} actions={
        <div className="flex gap-2 items-center">
          <Select value={memType} onChange={(e) => { setMemType(e.target.value); setPage(1); setIsSearching(false); }}
            >
            <option value="">{t("allTypes")}</option>
            <option value="episodic">{t("episodic")}</option>
            <option value="semantic">{t("semantic")}</option>
            <option value="entity">{t("entity")}</option>
            <option value="reflection">{t("reflection")}</option>
            <option value="permanent">{t("permanent")}</option>
          </Select>
          {selectedIds.size >= 2 && (
            <button onClick={() => setShowMerge(true)} className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-ok-subtle text-ok border border-[var(--ok)]">
              <Merge size={14} /> {t("mergeSelected")} ({selectedIds.size})
            </button>
          )}
          <button onClick={() => setShowCreate(!showCreate)} className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-accent text-primary-foreground hover:bg-[var(--accent-hover)] transition-[color,background-color,border-color,box-shadow,opacity]"><Plus size={14} /> {t("common:create")}</button>
        </div>
      }>
        {/* Search bar */}
        <div className="flex gap-2 mb-3">
          <input value={searchQuery} onChange={(e) => { setSearchQuery(e.target.value); if (!e.target.value) setIsSearching(false); }}
            onKeyDown={(e) => e.key === "Enter" && handleSearch()}
            placeholder={t("searchMemory")}
            className="flex-1 bg-elevated border border-input rounded-md px-3 py-1.5 text-sm text-foreground outline-none focus:border-ring" />
          <button onClick={handleSearch} className="px-3 py-1.5 text-xs font-medium rounded-md border border-border bg-elevated text-muted hover:bg-hover"><Search size={14} /></button>
          {isSearching && <button onClick={() => { setIsSearching(false); setSearchQuery(""); }} className="px-3 py-1.5 text-xs text-muted">{t("clearSearch")}</button>}
        </div>

        {/* Merge dialog */}
        {showMerge && (
          <div className="mb-4 p-3 rounded-md bg-elevated border border-[var(--ok)] space-y-2">
            <p className="text-xs text-muted">{t("mergePrompt", { count: selectedIds.size })} (ID: {Array.from(selectedIds).join(", ")})</p>
            <textarea value={mergeContent} onChange={(e) => setMergeContent(e.target.value)} rows={3} placeholder={t("mergeInputPlaceholder")}
              className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm text-foreground outline-none focus:border-ring resize-y" />
            <div className="flex justify-end gap-2">
              <button onClick={() => setShowMerge(false)} className="px-3 py-1 text-xs text-muted">{t("common:cancel")}</button>
              <button onClick={() => mergeContent && mergeMutation.mutate()} disabled={!mergeContent}
                className="px-3 py-1 text-xs font-medium rounded-md bg-accent text-primary-foreground hover:bg-accent-hover disabled:opacity-50">{t("common:merge")}</button>
            </div>
          </div>
        )}

        {/* Create form */}
        {showCreate && (
          <div className="mb-4 p-3 rounded-md bg-elevated border border-accent space-y-2">
            <div className="flex gap-2">
              <Select value={newType} onChange={(e) => setNewType(e.target.value)} >
                <option value="semantic">{t("semantic")}</option><option value="episodic">{t("episodic")}</option><option value="permanent">{t("permanent")}</option><option value="reflection">{t("reflection")}</option>
              </Select>
              <input type="number" step="0.1" min="0" max="1" value={newImportance} onChange={(e) => setNewImportance(Number(e.target.value))}
                className="w-20 bg-card border border-input rounded-md px-2 py-1 text-xs text-foreground outline-none" placeholder={t("importanceLabel")} />
            </div>
            <textarea value={newContent} onChange={(e) => setNewContent(e.target.value)} rows={3} placeholder={t("memoryContent")}
              className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm text-foreground outline-none focus:border-ring resize-y" />
            <div className="flex justify-end gap-2">
              <button onClick={() => setShowCreate(false)} className="px-3 py-1 text-xs text-muted">{t("common:cancel")}</button>
              <button onClick={() => newContent && createMutation.mutate()} disabled={!newContent}
                className="px-3 py-1 text-xs font-medium rounded-md bg-accent text-primary-foreground disabled:opacity-50">{t("common:create")}</button>
            </div>
          </div>
        )}

        {/* Memory list */}
        <div className="space-y-2 max-h-[500px] overflow-y-auto">
          {deleteMutation.error && <QueryError compact error={deleteMutation.error} />}
          {items.length === 0 && <p className="text-sm text-muted">{t("noMemory")}</p>}
          {items.map((item) => {
            const localId = !isSearching || item.source === "memory" ? memoryRecordId(item.id) : undefined;
            const id = Number(localId);
            const version = Number(item.version);
            const memoryType = String(item.type ?? item.memory_type ?? "unknown");
            const isEditing = editingId === id;
            const isSelected = selectedIds.has(id);
            const tags = (item.tags as string[]) || [];
            const accessCount = Number(item.access_count || 0);
            return (
              <div key={String(item.id)} className={cn("p-3 rounded-md border transition-[color,background-color,border-color,box-shadow,opacity]", isSelected ? "bg-ok-subtle border-[var(--ok)]" : "bg-elevated border-border")}>
                <div className="flex items-start justify-between gap-2 mb-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <input type="checkbox" disabled={!Number.isSafeInteger(id)} checked={isSelected} onChange={() => toggleSelect(id)} className="rounded" />
                    <span className="text-[11px] px-2 py-0.5 rounded-full border border-border text-muted">{memoryType}</span>
                    <span className="text-[11px] text-muted">{localId
                      ? <MemoryRecordLink reference={localId}>#{localId}</MemoryRecordLink>
                      : `#${String(item.id)}`}</span>
                    <span className="text-[11px] text-muted">{t("importanceLabel")}: {String(item.importance ?? "—")}</span>
                    {accessCount > 0 && <span className="text-[11px] text-muted">{t("accessLabel")}: {accessCount}</span>}
                    {!!item.source && <span className="text-[10px] px-1.5 py-0.5 rounded bg-secondary text-muted">{String(item.source)}</span>}
                  </div>
                  <div className="flex gap-1">
                    {Number.isSafeInteger(id) && tags.includes("type:reflection") && (
                      <>
                        <button
                          onClick={() => evidenceMutation.mutate({ id, signal: "confirm" })}
                          className="p-1 text-muted hover:text-ok transition-colors"
                          title={t("confirmEvidence")}>
                          <Check size={14} />
                        </button>
                        <button
                          onClick={() => evidenceMutation.mutate({ id, signal: "dispute" })}
                          className="p-1 text-muted hover:text-danger transition-colors"
                          title={t("disputeEvidence")}>
                          <ThumbsDown size={14} />
                        </button>
                      </>
                    )}
                    <button disabled={readForEdit.isPending || !Number.isSafeInteger(id) || memoryType === "entity"}
                      aria-label={t(isEditing ? "common:cancel" : "common:edit")}
                      onClick={() => { if (isEditing) { setEditingId(null); } else { readForEdit.mutate(id); } }}
                      className="p-1 text-muted hover:text-accent transition-colors">{isEditing ? <X size={14} /> : <Pencil size={14} />}</button>
                    <button aria-label={t("common:delete")} disabled={deleteMutation.isPending || !Number.isSafeInteger(id) || !Number.isSafeInteger(version) || version < 1}
                      onClick={() => deleteMutation.mutate({ id, version })} className="p-1 text-muted hover:text-danger transition-colors"><Trash2 size={14} /></button>
                  </div>
                </div>
                {tags.length > 0 && (
                  <div className="flex gap-1 flex-wrap mb-1">
                    {tags.map((tg) => <span key={tg} className="text-[10px] px-1.5 py-0.5 rounded-full bg-accent-subtle text-accent"><MemoryTagLink tag={tg} /></span>)}
                  </div>
                )}
                {isEditing ? (
                  <div className="space-y-2 mt-2">
                    <textarea aria-label={t("editMemoryContent")} value={editContent} onChange={(e) => setEditContent(e.target.value)} rows={3}
                      className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm text-foreground outline-none focus:border-ring resize-y" />
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-muted">{t("importanceLabel")}:</span>
                      <input type="number" step="0.1" min="0" max="1" value={editImportance} onChange={(e) => setEditImportance(Number(e.target.value))}
                        className="w-20 bg-card border border-input rounded-md px-2 py-1 text-xs text-foreground outline-none" />
                      <button onClick={() => updateMutation.mutate({ id, content: editContent, importance: editImportance })}
                        className="ml-auto flex items-center gap-1 px-3 py-1 text-xs font-medium rounded-md bg-accent text-primary-foreground"><Save size={12} /> {t("common:save")}</button>
                    </div>
                  </div>
                ) : (
                  <p className="text-sm text-foreground break-words">{String(item.content ?? item.snippet ?? "")}</p>
                )}
              </div>
            );
          })}
        </div>

        {/* Pagination */}
        {!isSearching && totalPages > 1 && (
          <div className="flex items-center justify-center gap-2 mt-4">
            <button onClick={() => setPage(Math.max(1, page - 1))} disabled={page <= 1}
              className="px-3 py-1 text-xs rounded-md border border-border text-muted disabled:opacity-30">{t("common:prev")}</button>
            <span className="text-xs text-muted">{page} / {totalPages}</span>
            <button onClick={() => setPage(Math.min(totalPages, page + 1))} disabled={page >= totalPages}
              className="px-3 py-1 text-xs rounded-md border border-border text-muted disabled:opacity-30">{t("common:next")}</button>
          </div>
        )}
      </Card>
      <MemoryTimeline />
    </div>
  );
}
