import type { ReplyCapabilities } from "./models";
import type { ReasoningEffort } from "./config";
import type { MessageMedia } from "./chat";

export interface MemoryIndexSyncResult {
  synced: number;
  unchanged: number;
  failed: number;
  removed: number;
  chunks: number;
}

export interface EmbeddingIndexStatus {
  state: "empty" | "ready" | "unverified" | "incompatible" | "unavailable";
  rebuild_required: boolean;
  reuse_revision?: string;
  indexed_dims: number | null;
  current_dims: number | null;
}

export interface MemoryHealth {
  total_memories: number;
  type_counts: Record<string, number>;
  warnings: string[];
  warn_threshold: number;
  files: number;
  chunks: number;
  embedding_cache: number;
  embedding_available: boolean;
  fts_available: boolean;
  embedding_pending?: { total: number };
  embedding_indexes?: Partial<Record<"memory" | "conversations", EmbeddingIndexStatus>>;
  embedding_domains?: Partial<Record<"text" | "vision", { model: string; available: boolean; dims: number | null }>>;
  cognee?: Pick<CogneeStatus, "availability" | "sync">;
}

/** GET /personas/ 的人设列表条目 */
export interface PersonaItem {
  key: string;
  name: string;
  description?: string;
}

export interface PersonaData {
  name?: string;
  description?: string;
  personality?: string[];
  [key: string]: unknown;
}

export type CogneeModelSource = "auto" | "model" | "custom";

export type CogneeReasoningEffort = "" | ReasoningEffort;

export interface CogneeChatModelConfig {
  source: CogneeModelSource;
  model_id: string;
  provider: string;
  model: string;
  api_key: string;
  endpoint: string;
  api_version: string;
  instructor_mode: string;
  max_completion_tokens: number;
  reasoning_effort: CogneeReasoningEffort;
  extra_args: Record<string, unknown>;
}

export interface CogneeChatTestResult {
  model: string;
  instructor_mode: string;
  node_count: number;
  edge_count: number;
  elapsed_ms: number;
}

export interface CogneeEmbeddingModelConfig {
  source: CogneeModelSource;
  model_id: string;
  provider: string;
  model: string;
  api_key: string;
  endpoint: string;
  dimensions: number;
}

export interface CogneeConfig {
  enabled: boolean;
  sync_enabled: boolean;
  recall_enabled: boolean;
  project_memories_enabled: boolean;
  project_graph_enabled: boolean;
  data_root: string;
  dataset_prefix: string;
  timeout_seconds: number;
  pipeline_timeout_seconds: number;
  improve_interval_seconds: number;
  sync_interval_seconds: number;
  sync_batch_size: number;
  sync_max_documents_per_group: number;
  sync_max_characters_per_group: number;
  max_retries: number;
  compact_enabled: boolean;
  compact_interval_seconds: number;
  compact_cleanup_interval_seconds: number;
  compact_cleanup_version_threshold: number;
  compact_cleanup_growth_mb: number;
  compact_max_versions_per_run: number;
  compact_cleanup_budget_seconds: number;
  compact_retention_days: number;
  write_breaker_enabled: boolean;
  write_breaker_threshold_mb: number;
  write_breaker_window_seconds: number;
  write_breaker_cooldown_seconds: number;
  native_watchdog_enabled: boolean;
  native_watchdog_restart_seconds: number;
  native_weight: number;
  cognee_weight: number;
  rrf_k: number;
  recall_pool_multiplier: number;
  search_types: string[];
  deep_search_types: string[];
  chat: CogneeChatModelConfig;
  embedding: CogneeEmbeddingModelConfig;
  /** 后端下发的下拉词汇（名单单一权威在后端 cognee 配置） */
  options: CogneeConfigOptions;
}

export interface CogneeConfigOptions {
  chat_providers: string[];
  embed_providers: string[];
  instructor_modes: string[];
  chat_modes?: {
    auto_model?: string;
    reasoning?: Record<string, ReplyCapabilities>;
    auto: string[];
    model: Record<string, string[]>;
    custom: Record<string, string[]>;
  };
  reasoning_efforts: CogneeReasoningEffort[];
  settings_fields: CogneeSettingField[];
}

export type CogneeSettingsSection = "models" | "recall" | "sync" | "storage";

export interface CogneeSettingField {
  key: string;
  type: "bool" | "int" | "float" | "string" | "string_list";
  section: CogneeSettingsSection;
  advanced?: boolean;
  min?: number;
  read_only?: boolean;
}

export interface CogneeResolvedInfo {
  provider?: string;
  model?: string;
  endpoint?: string;
  instructor_mode?: string;
  api_key_set?: boolean;
  request_timeout_seconds?: number;
}

export interface CogneeStorageInfo {
  total_bytes: number;
  data_bytes: number;
  lance_bytes: number;
  graph_bytes: number;
  metadata_bytes: number;
  other_bytes: number;
  protection_bytes?: number;
  computed_at?: number;
  datasets?: Record<string, { total_bytes: number; graph_bytes: number; lance_bytes: number }>;
}

export interface CogneeProjectionState {
  phase: "required" | "requested" | "scanning" | "building" | "verifying" | "ready" | "failed";
  rebuild_requested: boolean;
  rebuild_from_scratch?: boolean;
  namespace: string;
  previous_namespaces: string[];
  backup_path: string;
  counts: Record<string, number>;
  verified: number;
  legacy_preserved?: number;
  error: string;
  completed_at: number;
  started_at: number;
  memory_scanned: boolean;
  graph_scanned: boolean;
}

export interface CogneeCoverageRepairResult {
  queued: number;
  namespace: string;
  paused: boolean;
}

export interface CogneeBatchProgress {
  stage: string;
  items: number;
  attempt: number;
  dataset_name: string;
  started_at: number;
  elapsed_seconds: number;
  stage_elapsed_seconds: number;
  quiet_seconds: number;
  last_change_at: number;
  timeout_seconds: number;
  progress_checked_at: number;
  progress_error: string;
  documents?: {
    total: number;
    completed: number | null;
    fragments: number;
    fragments_completed: number | null;
    last_completed_at: number | null;
  } | null;
  documents_checked_at?: number;
  cleanup?: {
    total: number;
    completed: number;
    last_completed_at: number | null;
  } | null;
  pipeline: {
    status: string;
    completed_items: number | null;
    total_items: number | null;
    current_stage: string;
  } | null;
}

export type CogneeMaintenanceAction = "cleanup" | "compact" | "backfill" | "rebuild" | "freshRebuild";

export type CogneeIssueAction = "retry" | "skip";

export interface CogneeSyncIssue {
  queue_id: number;
  entry_kind: "memory" | "graph_node";
  entry_id: number;
  reference: string | null;
  operation: "upsert" | "delete";
  status: "pending" | "processing" | "failed";
  attempts: number;
  revision: string;
  reason: "policy" | "context" | "timeout" | "rate_limit" | "access" | "structure" | "output_limit" | "other";
  fields?: string[];
  actions: CogneeIssueAction[];
}

export interface CogneeStatus {
  retirement?: {
    running: boolean;
    dataset_id: string;
    dataset_name: string;
    namespace?: string;
    datasets?: number;
    deleted_datasets?: number;
    stage: string;
    documents: number;
    preserved: number;
    backup_path: string;
    error: string;
    completed_at: number;
  } | null;
  projection?: CogneeProjectionState | null;
  availability: {
    installed: boolean;
    enabled: boolean;
    ready: boolean;
    configuration_required: boolean;
    version: string;
    reason: string;
  };
  resolved: {
    chat?: CogneeResolvedInfo;
    embedding?: CogneeResolvedInfo;
  };
  storage?: CogneeStorageInfo;
  sync: {
    enabled: boolean;
    running: boolean;
    pending: number;
    failed: number;
    synced: number;
    processing?: number;
    retrying?: number;
    next_retry_at?: number;
    extraction_resume_at?: number;
    active?: CogneeBatchProgress | null;
    pause_requested?: boolean;
    paused?: boolean;
    paused_until?: number;
    pause_reason?: string;
    last_error: string;
    publication?: { phase: string; error: string; commits: number; cloned_bytes: number; copied_bytes: number };
    configuration_pending?: boolean;
    configuration_error?: string;
    last_compact_at?: number;
    last_compact_summary?: string;
    maintenance?: {
      mode: "cleanup" | "compact"; phase: "queued" | "running";
      rounds_completed: number; old_versions_removed: number; bytes_reclaimed: number;
    } | null;
  };
}

export interface ProbeScopeStatus {
  scope: string;
  running: boolean;
  rendered_chars: number;
  rendered_preview: string;
  age_seconds: number;
}

export interface ProbeStatus {
  enabled: boolean;
  inject_enabled: boolean;
  counters: Record<string, number>;
  scopes: ProbeScopeStatus[];
}

export interface CogneeDataset {
  id: string;
  name: string;
  document_count?: number;
  processed_count?: number;
  [key: string]: unknown;
}

export interface CogneeGeneration {
  namespace: string;
  current: boolean;
  phase: string;
  datasets: CogneeDataset[];
  document_count: number | null;
  processed_count: number | null;
  storage: { total_bytes: number; graph_bytes: number; lance_bytes: number } | null;
}

export interface CogneeDatasetCatalog {
  items: CogneeDataset[];
  generations?: CogneeGeneration[];
  storage_computed_at?: number;
  ready: boolean;
  busy: boolean;
  updated_at: number;
  error: string;
}

export interface RecallTestPlan {
  queries: string[];
  entities: string[];
  node_keys: string[];
  node_labels: string[];
  deep_needed: boolean;
  rationale: string;
}

export interface MemoryOrigin {
  kind: "conversation_summary" | "agent_note" | "event_note";
  file_path?: string;
  part?: number;
  quote?: string;
  role?: "user" | "assistant";
  scope: string;
  message_ids?: number[];
  started_at?: number;
  ended_at?: number;
}

export interface MemoryProvenance {
  via_note?: string;
  via_memory?: string;
  via_relations?: string[];
  via_predicates?: string[];
  note_heading?: string;
  note_section_line?: number;
  origins?: MemoryOrigin[];
  origin_count?: number;
  activity_date?: string;
  temporal_scope?: string;
  recorded_by?: string;
  attribution?: "recorded" | "unrecorded";
  [key: string]: unknown;
}

export interface RecallTestItem {
  id: string;
  memory_ref?: string;
  source: "memory" | "file" | "cognee_chunk" | "cognee_graph";
  score: number;
  content: string;
  type: string;
  tags: string[];
  dataset: string;
  path: string;
  provenance: MemoryProvenance;
  timestamp?: number;
  sensitivity?: string;
  start_line?: number;
  end_line?: number;
}

export interface RecallTestForgotten {
  id: number;
  gist_withheld?: boolean;
  kind?: string;
  score?: number;
  content?: string;
  gist?: string;
  [key: string]: unknown;
}

export interface RecallTestResult {
  plan: RecallTestPlan;
  depth: "shallow" | "deep" | "overview";
  cognee: {
    enabled: boolean;
    recall_enabled: boolean;
    datasets: string[];
    search_types: string[];
  };
  items: RecallTestItem[];
  relations: string[];
  forgotten: RecallTestForgotten[];
  timings: {
    plan_ms?: number;
    search_ms?: number;
    total_ms?: number;
    [key: string]: number | undefined;
  };
}

export interface LTMItem {
  id: number;
  content: string;
  memory_type: string;
  importance: number;
  tags?: string[];
  created_at?: string;
  updated_at?: string;
  source?: string;
}

export type MemoryFileState = "current" | "matched" | "changed" | "unverified" | "unavailable" | "unversioned" | "receipt_only";
export interface NavigationResource {
  root?: "workspace" | "uploads"; file_state?: MemoryFileState; current_reference?: string;
  requested_revision?: string; revision?: string; dependencies?: string[]; registered?: boolean;
  artifacts?: { path: string; file_state?: MemoryFileState; receipts: { scope: string; message_id: string }[] }[];
  excerpt?: string; content?: string; note?: string; description?: string; title?: string; label?: string;
  name?: string; status?: string; state?: string; role?: string; scope?: string; path?: string; reference?: string;
  subject?: string; predicate?: string; object?: string; source?: string; verification?: string;
  evidence?: string; source_current?: boolean | null; version?: number; coverage?: string;
}
export interface NavigationRelation {
  reference: string; subject: string; predicate: string; object: string; verification: string; source?: string | null; source_current?: boolean | null;
}
export interface NavigationCitation {
  direction: "incoming" | "outgoing"; path: string; line: number; heading: string; target: string;
  resource?: NavigationResource;
  source_version?: number; source_state?: ConclusionState; review_reference?: string;
}
export type MemoryNavigationPage = { status: "unavailable" } | {
  status: "available"; reference: string; resource: NavigationResource; citations: NavigationCitation[];
  coverage: "indexed" | "partial"; next_offset: number | null; linked_to?: string[]; linked_from?: string[];
  section_links?: Pick<NavigationCitation, "path" | "line" | "heading" | "target">[];
  members?: string[]; tags?: string[]; cited_by?: string[]; relations?: NavigationRelation[];
  sources?: { reference: string; status: "available" | "unavailable" | "referenced"; resource: NavigationResource | null }[];
};

export interface GoalStep {
  step_id?: string;
  index?: number;
  content?: string;
  step?: string;
  status: "pending" | "in_progress" | "completed" | "skipped";
  note?: string;
}

export interface GoalData {
  version: number;
  archived?: boolean;
  archive_reason?: string;
  goal_id: string;
  title: string;
  description?: string;
  status: string;
  steps: GoalStep[];
  due_time?: string;
  recurring?: boolean;
  created_at: string;
  updated_at: string;
  memory_id?: number;
}

export interface EntityProfile {
  scope_type: string;
  scope_id: string;
  personality: string;
  revision: string;
  conv_num: number;
  conv_update_num: number;
}

export interface MemoryListItem {
  merge_blocked?: boolean;
  id: string | number;
  type: string;
  content: string;
  source: string;
  importance: number;
  tags: string[];
  access_count: number;
  version: number;
}

export interface MemorySearchHit {
  merge_blocked?: boolean;
  id: string;
  reference?: string;
  path?: string;
  start_line?: number;
  end_line?: number;
  snippet: string;
  source: string;
  memory_type: string;
  score: number;
  tags: string[];
  version?: number;
}

export interface MergeCandidate {
  id: number;
  version: number;
  content: string;
}

export interface MemoryMergeReceipt {
  ok: true;
  keep_id: number;
  merged_from: number[];
}

export interface MemoryRecord {
  id: number;
  content: string;
  memory_type: string;
  importance: number;
  tags: string[];
  version: number;
}

export interface MemoryEdit {
  base: MemoryRecord;
  content: string;
  importance: number;
  error?: unknown;
}

export type MemorySource =
  | { status: "active" | "archived"; reference: string; content: string; tags: string[]; version?: number; merge_blocked?: boolean;
      timestamp: number; provenance: MemoryProvenance; sensitivity: string;
      citing_notes?: { path: string; line: number; heading: string }[]; linked_from?: string[] }
  | { status: "tombstone"; reference: string; gist: string | null; gist_withheld: boolean; redirect_ref?: string }
  | { status: "merged" };

export interface ConvMessage {
  id: number;
  role: string;
  content: string;
  display_content?: string;
  /** 仅含服务端可按已有上传接口提供的附件。 */
  uploads?: Record<string, MessageMedia>;
  cancelled?: boolean;
  ts_ns: number;
  cursor_ts: string;
  media?: MessageMedia;
}

export interface ConvScope {
  scope_type: string;
  scope_id: string;
  count: number;
  last_ts: number;
  preview: string;
}

type ConclusionState = "current" | "needs_review" | "new_evidence";

export interface NoteSnapshot {
  content: string;
  revision: string;
  conclusions?: { line: number; status: ConclusionState; review_references?: string[] }[];
}

export interface MemoryFileInfo {
  revision?: string;
  path: string;
  lines: string;
  size: string;
}

export interface MemoryDocument {
  stale?: boolean;
  reference?: string | null;
  path: string;
  name: string;
  size: number;
  chunks: number;
  indexed_at: number;
}

export interface UnifiedTag {
  name: string;
  description: string;
  builtin: boolean;
  sources: Array<"message" | "tool" | "custom">;
  tool_count: number;
  tools: string[];
  message_key: boolean;
}
export interface EntityAlias {
  scope_type: string;
  scope_id: string;
  primary_scope_type: string;
  primary_scope_id: string;
}

export interface ProfileWriteResult {
  revision: string;
  changed: boolean;
  synced: boolean;
  operation_id: string;
}

export interface ProfileOperation {
  id: number;
  operation_id: string;
  scope_type: string;
  scope_id: string;
  action: string;
  actor: string;
  reason: string;
  source_memory_id: number | null;
  created_at: number;
  synced: boolean;
  error: string;
}

export interface ProfileOperationDetail extends ProfileOperation {
  before_content: string;
  after_content: string;
  diff: string;
}

export interface MemoryOperation {
  id: number;
  memory_id: number;
  action: string;
  actor: string;
  detail: string;
  timestamp: number;
  data: { version?: number; content_changed?: boolean; status_before?: string; status_after?: string;
    reason?: string; error?: string; operation_id?: string };
}

export interface OperationPage<T> {
  items: T[];
  next_cursor: number | null;
  retention_days?: number;
}

export interface GoalUpdate {
  expected_version: number;
  title?: string;
  description?: string;
  status?: string;
  steps?: GoalStep[];
  due_time?: string | null;
  recurring?: boolean;
}
