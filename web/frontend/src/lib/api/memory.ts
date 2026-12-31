/** 记忆域 API — 长期记忆 / 便签 / 图谱 / 标签。 */

import { api } from "./client";
import type {
  EntityProfile, EntityAlias, ProfileWriteResult, ProfileOperation, ProfileOperationDetail, MemoryOperation, OperationPage, MemoryRecord,
  CogneeChatModelConfig, CogneeChatTestResult, CogneeConfig, ConvMessage, ConvScope,
  CogneeCoverageRepairResult,
  CogneeDatasetCatalog,
  CogneeIssueAction, CogneeStatus, CogneeSyncIssue,
  GoalData, GoalUpdate,
  GraphData,
  GraphEdge,
  GraphNode,
  GraphNodeDetail,
  GraphPath,
  MemoryDocument, MemoryNavigationPage, MemorySource, RecallTestResult,
  MemoryFileInfo, NoteSnapshot,
  MemoryHealth, MemoryIndexSyncResult, MemoryListItem, MemorySearchHit,
  MergeCandidate, MemoryMergeReceipt,
  ProbeStatus,
  UnifiedTag,
} from "@/lib/types";

export const memoryApi = {
  navigate: (reference: string, offset: number, chatId?: string, signal?: AbortSignal) =>
    api.get<MemoryNavigationPage>("/memory/navigation", {
      params: { reference, offset, chat_id: chatId }, signal, errorFeedback: "local",
    }),
  health: (signal?: AbortSignal) => api.get<MemoryHealth | { error: string }>("/memory/health", { signal, errorFeedback: "local" }),
  cognee: {
    status: () => api.get<CogneeStatus>("/memory/cognee/status"),
    issues: (after: number) => api.get<{ items: CogneeSyncIssue[]; next_after: number | null }>(
      "/memory/cognee/issues", { params: { after }, errorFeedback: "local" }),
    resolveIssue: (item: CogneeSyncIssue, action: CogneeIssueAction) =>
      api.post<{ queue_id: number; status: "queued" | "skipped" }>(
        `/memory/cognee/issues/${item.queue_id}`, { revision: item.revision, action }, { errorFeedback: "local" }),
    getConfig: () => api.get<CogneeConfig>("/memory/cognee/config"),
    saveConfig: (data: Partial<CogneeConfig>) => api.put<CogneeConfig>("/memory/cognee/config", data),
    testChat: (draft: CogneeChatModelConfig) =>
      api.post<CogneeChatTestResult>("/memory/cognee/test-chat", draft, { timeout: 0, errorFeedback: "local" }),
    retireDataset: (id: string) => api.delete(`/memory/cognee/datasets/${encodeURIComponent(id)}`),
    retireGeneration: (namespace: string) => api.delete(`/memory/cognee/generations/${encodeURIComponent(namespace)}`),
    retry: (errorFeedback: "global" | "local" = "global") => api.post("/memory/cognee/retry", null, { errorFeedback }),
    repairCoverage: (namespace: string) => api.post<CogneeCoverageRepairResult>(
      "/memory/cognee/repair-coverage", null, { params: { namespace }, errorFeedback: "local" }),
    rebuild: (restart = false) => api.post<{ ok: boolean; scheduled: boolean }>("/memory/cognee/rebuild", null, { params: { restart } }),
    compact: (pruneOnly = false) =>
      api.post<{ ok: boolean; scheduled?: boolean; result?: { bytes_reclaimed?: number }; error?: string }>(
        "/memory/cognee/compact",
        null, { params: { prune_only: pruneOnly }, errorFeedback: "local" },
      ),
    backfill: (limit = 0, dryRun = true) =>
      api.post("/memory/cognee/backfill", { limit, dry_run: dryRun }),
    datasets: () => api.get<CogneeDatasetCatalog>("/memory/cognee/datasets"),
    probeStatus: () => api.get<ProbeStatus>("/memory/probe-status"),
    improve: (datasetName: string, reviewConflicts = false) =>
      api.post("/memory/cognee/improve", { dataset_name: datasetName,
        review_conflicts: reviewConflicts, build_global_context_index: !reviewConflicts }),
  },
  stm: {
    list: () => api.get("/memory/stm"),
    delete: (index: number) => api.delete(`/memory/stm/${index}`),
    clear: () => api.delete("/memory/stm"),
    status: () => api.get("/memory/stm/status"),
  },
  ltm: {
    list: (memoryType?: string, limit = 200) =>
      api.get("/memory/ltm", { params: { memory_type: memoryType, limit } }),
    get: (id: number, signal?: AbortSignal) =>
      api.get<MemoryRecord>(`/memory/ltm/${id}`, { params: { view: "edit" }, signal, errorFeedback: "local" }),
    source: (id: string) => api.get<MemorySource>(`/memory/ltm/${id}/source`, { errorFeedback: "local" }),
    create: (content: string, memoryType = "semantic", importance = 0.5, tags?: string[]) =>
      api.post<{ id: number }>("/memory/ltm", { content, memory_type: memoryType, importance, tags }, { errorFeedback: "local" }),
    update: (id: number, content: string, importance: number, expectedVersion: number, tags?: string[]) =>
      api.put<{ ok: true; version: number }>(`/memory/ltm/${id}`,
        { content, importance, tags, expected_version: expectedVersion }, { errorFeedback: "local" }),
    delete: (id: number, expectedVersion: number) =>
      api.delete(`/memory/ltm/${id}`, { params: { expected_version: expectedVersion }, errorFeedback: "local" }),
    clear: (memoryType?: string) => api.delete("/memory/ltm", { params: { memory_type: memoryType } }),
    stats: () => api.get("/memory/ltm/stats"),
    search: (query: string, { signal, tags, limit = 20 }: { signal?: AbortSignal; tags?: string; limit?: number } = {}) =>
      api.get<MemorySearchHit[]>("/memory/ltm/search", { params: { query, tags, limit }, signal, errorFeedback: "local" }),
    paginated: (page = 1, pageSize = 50, memoryType?: string, signal?: AbortSignal) =>
      api.get<{ items: MemoryListItem[]; total: number; pages: number }>("/memory/ltm/paginated", {
        params: { page, page_size: pageSize, memory_type: memoryType }, signal, errorFeedback: "local",
      }),
    merge: (selection: MergeCandidate[], content: string) =>
      api.post<MemoryMergeReceipt>("/memory/ltm/merge", {
        ids: selection.map(item => item.id), content,
        expected_versions: Object.fromEntries(selection.map(item => [item.id, item.version])),
      }, { errorFeedback: "local" }),
    evidence: (id: number, signal: "confirm" | "dispute") =>
      api.post(`/memory/ltm/${id}/evidence`, { signal }),
  },
  recallTest: (data: {
    query: string;
    depth?: "shallow" | "deep" | "overview";
    tags?: string[];
    entity_scope?: string;
    limit?: number;
    search_types?: string[];
  }) => api.post<RecallTestResult | { error: string }>("/memory/recall-test", data, { timeout: 120_000, errorFeedback: "local" }),
  conv: {
    scopes: (q: string, limit: number, offset: number, signal?: AbortSignal) =>
      api.get<ConvScope[]>("/memory/conversations/scopes", { params: { q: q || undefined, limit, offset }, signal, errorFeedback: "local" }),
    messages: (
      scopeType: string,
      scopeId: string,
      filters: { limit: number; q?: string; before_id?: number; before_ts_ns?: string; ts_from?: number; ts_until?: number },
      signal?: AbortSignal,
    ) =>
      api.get<ConvMessage[]>("/memory/conversations", {
        params: { scope_type: scopeType, scope_id: scopeId, ...filters }, signal, errorFeedback: "local",
      }),
    delete: (rowId: number) => api.delete(`/memory/conversations/${rowId}`, { errorFeedback: "local" }),
    context: (scopeType: string, scopeId: string, rowId: number, signal: AbortSignal) =>
      api.get<ConvMessage[]>(`/memory/conversations/${rowId}/context`, {
        params: { scope_type: scopeType, scope_id: scopeId }, signal, errorFeedback: "local",
      }),
    clear: (scopeType: string, scopeId: string) =>
      api.post("/memory/conversations/clear", { scope_type: scopeType, scope_id: scopeId }, { errorFeedback: "local" }),
  },
  entities: {
    list: () => api.get<EntityProfile[]>("/memory/entities"),
    save: (scopeType: string, scopeId: string, personality: string, revision: string) =>
      api.put<ProfileWriteResult>("/memory/entities", { scope_type: scopeType, scope_id: scopeId, personality, revision }, { errorFeedback: "local" }),
    delete: (scopeType: string, scopeId: string, revision: string) =>
      api.post<ProfileWriteResult>("/memory/entities/delete", { scope_type: scopeType, scope_id: scopeId, revision }, { errorFeedback: "local" }),
    timeline: (scopeType = "", scopeId = "", beforeId = 0, signal?: AbortSignal) =>
      api.get<OperationPage<ProfileOperation>>("/memory/entities/timeline", {
        params: { scope_type: scopeType, scope_id: scopeId, before_id: beforeId }, signal,
      }),
    operation: (id: string, signal?: AbortSignal) =>
      api.get<ProfileOperationDetail>(`/memory/entities/operations/${encodeURIComponent(id)}`, { signal }),
    sync: (id: string) => api.post<ProfileWriteResult>(`/memory/entities/operations/${encodeURIComponent(id)}/sync`, null, { errorFeedback: "local" }),
    aliases: () => api.get<EntityAlias[]>("/memory/entities/aliases"),
    link: (srcType: string, srcId: string, tgtType: string, tgtId: string) =>
      api.post("/memory/entities/link", {
        source_scope_type: srcType, source_scope_id: srcId,
        target_scope_type: tgtType, target_scope_id: tgtId,
      }),
    unlink: (scopeType: string, scopeId: string) =>
      api.post("/memory/entities/unlink", { scope_type: scopeType, scope_id: scopeId }),
  },
  timeline: (memoryId: string | number = 0, beforeId = 0, signal?: AbortSignal) => api.get<OperationPage<MemoryOperation>>("/memory/timeline", {
    params: { memory_id: memoryId, before_id: beforeId }, signal,
  }),
  notes: {
    read: () => api.get<NoteSnapshot & { path: string }>("/memory/notes"),
    write: (content: string, expected_revision: string) =>
      api.put<{ revision: string }>("/memory/notes", { content, expected_revision }, { errorFeedback: "local" }),
  },
  rules: {
    get: () => api.get<{ content: string }>("/memory/rules"),
    save: (content: string) => api.put("/memory/rules", { content }),
  },
  files: {
    list: () => api.get<MemoryFileInfo[]>("/memory/files"),
    read: (path: string) => api.get<NoteSnapshot>("/memory/files/content", { params: { path } }),
    write: (path: string, content: string, expected_revision: string) =>
      api.put<{ revision: string }>("/memory/files/content", { path, content, expected_revision }, { errorFeedback: "local" }),
    delete: ({ path, revision }: MemoryFileInfo) => api.delete("/memory/files", { params: { path, expected_revision: revision } }),
  },
  index: {
    status: (signal?: AbortSignal) => api.get<Record<string, number | boolean> | { error: string }>("/memory/index/status", { signal, errorFeedback: "local" }),
    resync: (force = false) => api.post<MemoryIndexSyncResult | { error: string }>("/memory/index/resync", null, { params: { force } }),
    cleanCache: () => api.post("/memory/index/clean-cache"),
    rebuildVectors: () => api.post("/memory/embedding/rebuild"),
    reuseVectors: (index: "memory" | "conversations", revision: string) =>
      api.post<{ ok: boolean; dims: number }>(`/memory/embedding/reuse/${index}`, { revision }, { errorFeedback: "local" }),
    recoverVectors: (index: "memory" | "conversations") => api.post(`/memory/embedding/recover/${index}`),
  },
  documents: {
    contentUrl: (name: string) => `/api/memory/documents/content?${new URLSearchParams({ name })}`,
    list: (signal?: AbortSignal) => api.get<MemoryDocument[]>("/memory/documents", { signal, errorFeedback: "local" }),
    upload: (file: File) => {
      const form = new FormData();
      form.append("file", file);
      return api.post<{ ok?: boolean; error?: string; chunks?: number }>("/memory/documents/upload", form, {
        headers: { "Content-Type": "multipart/form-data" }, errorFeedback: "local",
      });
    },
    delete: (path: string) => api.delete<{ ok?: boolean; error?: string }>("/memory/documents", { params: { path }, errorFeedback: "local" }),
  },
  goals: {
    list: (status = "all", includeArchived = false) =>
      api.get<{ goals: GoalData[] }>("/memory/goals", { params: { status, include_archived: includeArchived } }),
    get: (goalId: string) => api.get(`/memory/goals/${encodeURIComponent(goalId)}`),
    create: (title: string, description = "", steps?: string[], due_time?: string, recurring?: boolean) =>
      api.post("/memory/goals", { title, description, steps, ...(due_time ? { due_time } : {}), ...(recurring ? { recurring } : {}) }),
    update: (goalId: string, data: GoalUpdate) =>
      api.put(`/memory/goals/${encodeURIComponent(goalId)}`, data),
    restore: (goalId: string, version: number) =>
      api.post<{ ok: boolean }>(`/memory/goals/${encodeURIComponent(goalId)}/restore`, { expected_version: version }),
    delete: (goalId: string, expectedVersion: number) =>
      api.delete(`/memory/goals/${encodeURIComponent(goalId)}`, { params: { expected_version: expectedVersion }, errorFeedback: "local" }),
  },
};

// MCP

export const tagsApi = {
  unified: () => api.get<UnifiedTag[]>("/tags/unified"),
  toolTags: () => api.get<string[]>("/tags/tool"),
  createMessageTag: (name: string, description: string) =>
    api.post("/tags/message", { name, description }),
  deleteMessageTag: (name: string) =>
    api.delete(`/tags/message/${encodeURIComponent(name)}`),
};

// System

export const graphApi = {
  get: (params?: { predicate?: string; origin?: string; include_archived?: boolean; limit?: number }) =>
    api.get<GraphData>("/memory/graph", { params }),
  path: (start: string, end: string, verifiedOnly: boolean, signal?: AbortSignal) =>
    api.get<GraphPath>("/memory/graph/path", { params: { start, end, verified_only: verifiedOnly }, signal }),
  nodeDetail: (node: string) =>
    api.get<GraphNodeDetail>("/memory/graph/node_detail", { params: { node } }),
  neighborhood: (node: string, depth = 1) =>
    api.get<{ found: boolean; node: GraphNode | null; nodes: GraphNode[]; edges: GraphEdge[] }>(
      "/memory/graph/neighborhood", { params: { node, depth } }),
  upsertNode: (data: { node_key: string; label?: string; metadata?: Record<string, unknown> }) =>
    api.post<{ ok: boolean; node: GraphNode }>("/memory/graph/nodes", data),
  deleteNode: (node_key: string) =>
    api.post<{ ok: boolean }>("/memory/graph/nodes/delete", { node_key }),
  addEdge: (data: {
    subject: string; predicate: string; object: string;
    symmetric?: boolean; strength?: number; evidence?: string;
  }) => api.post<{ ok: boolean; edge: GraphEdge }>("/memory/graph/edges", data),
  updateEdge: (edgeId: number, data: {
    predicate?: string; strength?: number; evidence?: string; symmetric?: boolean;
    verification?: string; verification_reason?: string; expected_revision?: string;
  }) => api.put<{ ok: boolean; edge: GraphEdge }>(`/memory/graph/edges/${edgeId}`, data),
  deleteEdge: (edgeId: number) =>
    api.post<{ ok: boolean }>(`/memory/graph/edges/${edgeId}/delete`),
  mergeNodes: (source_key: string, target_key: string) =>
    api.post<{ ok: boolean; edges_moved: number; edges_merged: number }>(
      "/memory/graph/merge", { source_key, target_key }),
};

// ── 用户 hooks（/hooks，config/hooks.json 管理面） ──
