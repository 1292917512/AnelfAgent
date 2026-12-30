// ======================================================================
// Context Providers（实体上下文注入）
// ======================================================================

export interface ProviderMetric {
  name: string;
  priority: number;
  max_tokens: number;
  scope_filter: string | null;
  /** 所属工具分组（实体启停门控依据）；null = 全局常驻 */
  group?: string | null;
  /** 是否处于注入活动状态（分组工具全禁用时为 false，停止采集与注入） */
  active?: boolean;
  description: string;
  tokens: number;
  requested_tokens?: number;
  omitted_by_budget?: boolean;
  bytes: number;
  cost_ms: number;
  ready: boolean;
  fetched_at: number;
  last_error: string;
  call_count: number;
  /** 最近一次收集中是否实际注入了内容（false = 已注册但未注入，如直播模式关闭） */
  injecting?: boolean;
  /** 最近一次实际注入时间（epoch 秒，0=未注入过） */
  injected_at?: number;
  /** 注入开关配置键（<组名>_context_inject 约定）；null = 无开关 */
  inject_key?: string | null;
  /** 最近一次实际注入的正文（跨 scope 取最新；null = 从未注入） */
  last_content?: string | null;
  /** 该次注入的时间（epoch 秒）与归属 scope */
  last_content_at?: number;
  last_content_scope?: string;
}

export interface ContextProviderStatus {
  total_budget: number;
  static_estimate: number;
  current_used: number;
  requested_tokens?: number;
  peak_used: number;
  providers: ProviderMetric[];
  /** 面板口径：数据归属的会话 scope（全 scope 最近一次收集；无记录为空） */
  scope?: string;
  /** 该次收集的时间（epoch 秒，0=尚无收集记录） */
  collected_at?: number;
}

// ======================================================================
// Context Snapshot（上下文快照）
// ======================================================================

export interface SnapshotMessage {
  role: string;
  content: string;
  tool_calls?: unknown[] | null;
  tool_call_id?: string | null;
}

export interface SnapshotSection {
  layer: string;
  label: string;
  count: number;
  chars: number;
  estimated_tokens: number;
  /** 本节内容哈希（快照间变更对比基线） */
  hash?: string;
  /** 与上一次快照对比是否变更；null/undefined = 首次快照无基线 */
  changed?: boolean | null;
  /** 与上一次快照逐字节一致的前缀条数（null = 无基线）；其后为本轮新增/变化 */
  stable_count?: number | null;
  /** 本轮新增/变化的条数（count - stable_count；null = 无基线） */
  new_count?: number | null;
  /** 变动率（值越大变动越频繁，来自构建管线注册中心） */
  volatility?: number | null;
  /** 变动率分档（静态/低频/周期/追加/每会话/每轮） */
  volatility_label?: string | null;
  messages: SnapshotMessage[];
}

/** 全局前缀断链点：按 wire 顺序首个字节分歧位置（layer=null 表示全前缀稳定） */
export interface SnapshotPrefixBreak {
  layer: string | null;
  label: string | null;
  /** 断链消息在本层内的 0 起索引 */
  index: number | null;
  /** 断链点之前的全部 tokens（本轮可命中缓存的上限估计） */
  before_tokens: number;
}

/** 单次 LLM 调用的缓存用量记录 */
export interface CacheCallRecord {
  call_id?: string;
  scope?: string;
  ts: number;
  /** 调用用途（reply=主对话 / reflect=辅助调用） */
  kind?: string;
  /** 模型名 */
  model?: string;
  /** 该模型流式 usage 缺缓存字段（缓存生效但不可度量） */
  unobservable?: boolean;
  prompt_tokens: number;
  total_input_tokens?: number;
  cache_read_input_tokens: number;
  cache_creation_input_tokens: number;
  cache_hit_rate: number;
}

/** 缓存聚合统计（最近若干次调用） */
export interface CacheStatsSummary {
  sample_count: number;
  avg_cache_hit_rate: number;
  weighted_cache_hit_rate?: number | null;
  observable_count?: number;
  missing_usage_count?: number;
  total_input_tokens?: number;
  uncached_input_tokens?: number;
  median_ttft_ms?: number | null;
  total_prompt_tokens: number;
  total_cache_read_tokens: number;
  total_cache_creation_tokens: number;
  /** 未返回 usage 的调用次数（流式端点/网关可能丢弃 usage） */
  no_usage_count: number;
  /** 流式缺缓存字段、无法度量的调用次数 */
  unobservable_count?: number;
}

export interface CacheGroup extends Omit<CacheStatsSummary, "no_usage_count"> {
  kind: string;
  model: string;
  protocol: string;
  phase: string;
  request_change?: CacheAttempt["tool_change"] | "settings" | "retry" | "unknown" | "";
}

export interface CacheWindowSummary extends CacheStatsSummary {
  groups?: CacheGroup[];
}

/** 发送参数差异，不含参数原值。 */
export interface CacheAttempt {
  protocol: string;
  tool_change?: "initial" | "stable" | "append" | "remove" | "reorder" | "definition" | "membership";
  tool_count?: number;
  previous_tools?: number;
  shared_tools?: number;
  changed_fields?: string[];
  gap_ms?: number;
  observation_error?: string;
}

export interface CacheRequest extends CacheAttempt {
  phase: string;
  attempts: number;
  /** 重试时另存首发相对同会话、同用途上次成功调用的变化。 */
  first_attempt?: CacheAttempt;
}

/** 快照的缓存观测区块 */
export interface SnapshotCacheInfo {
  /** 缺省表示旧快照未关联响应，不能借用其他调用的用量 */
  status?: "pending" | "completed" | "failed" | "cancelled";
  call?: CacheCallRecord | null;
  request?: CacheRequest;
  /** 捕获前最近 N 次主对话调用聚合，独立于本次调用 */
  recent: CacheStatsSummary;
  /** 最近 N 次全部调用聚合 */
  recent_all?: CacheStatsSummary;
  /** 从头连续未变更 section 的估算 tokens（近似可复用缓存前缀）；null = 首次快照无基线 */
  estimated_cacheable_prefix_tokens: number | null;
  /** 稳定消息层的 tokens 估算，不包含工具 schema 或供应商适配 */
  expected_prefix_tokens?: number | null;
}

export interface ContextSnapshotData {
  call_id?: string;
  scope?: string;
  kind?: string;
  completed_at?: number;
  captured_at: number;
  model: string;
  model_context_window: number;
  /** 消息正文及消息结构的估算 tokens（不含工具 schema） */
  message_tokens?: number;
  /** 工具 schema 的估算 tokens */
  tool_schema_tokens?: number;
  estimated_tokens: number;
  message_count: number;
  tool_count: number;
  tool_names: string[];
  tool_costs?: { name: string; group: string; tokens: number; added: boolean }[];
  tool_token_delta?: number | null;
  tools: unknown[];
  sections: SnapshotSection[];
  /** 全局前缀断链点（null/缺省 = 无基线） */
  prefix_break?: SnapshotPrefixBreak | null;
  cache?: SnapshotCacheInfo;
}

export interface SnapshotStatus {
  armed: boolean;
  provider_cache?: CacheWindowSummary & { reply?: CacheWindowSummary };
  /** 连续捕获模式（每次 LLM 调用都捕获快照） */
  continuous: boolean;
  has_snapshot: boolean;
  captured_at: number | null;
  model: string | null;
  model_context_window: number | null;
  message_tokens?: number | null;
  tool_schema_tokens?: number | null;
  estimated_tokens: number | null;
  message_count: number | null;
  tool_count: number | null;
}

/** 连续捕获的紧凑记录（records.jsonl 每行，供外部调试轮询） */
export interface SnapshotRecord {
  call_id?: string;
  scope?: string;
  kind?: string;
  completed_at?: number;
  captured_at: number;
  /** 对应完整快照文件名（logs/context_snapshots/） */
  file: string;
  model: string;
  message_tokens?: number;
  tool_schema_tokens?: number;
  estimated_tokens: number;
  message_count: number;
  tool_count: number;
  sections: Array<{
    layer: string;
    count: number;
    chars: number;
    estimated_tokens: number;
    hash?: string;
    changed?: boolean | null;
  }>;
  cache?: SnapshotCacheInfo;
}

export interface SnapshotResponse {
  status: SnapshotStatus;
  snapshot: ContextSnapshotData | null;
}

export interface SnapshotListItem {
  cache_request?: CacheRequest | null;
  call_id?: string;
  scope?: string;
  cache_status?: SnapshotCacheInfo["status"] | "unlinked";
  cache_unobservable?: boolean;
  filename: string;
  captured_at: number;
  model: string;
  /** 调用用途（reply=主对话 / reflect=任务·反思等辅助调用；旧快照为空） */
  kind?: string;
  /** 前缀字节是否稳定（除工具链/执行态外所有 section 未变；null=无基线） */
  prefix_stable?: boolean | null;
  /** 合法断裂原因（fold=对话折叠 / compress=上下文压缩；null=不在合法断裂窗口） */
  legal_break?: string | null;
  model_context_window: number;
  message_tokens?: number;
  tool_schema_tokens?: number;
  estimated_tokens: number;
  message_count: number;
  tool_count: number;
  /** 本次响应的缓存命中率 0~1（未关联或不可观测为 null） */
  cache_hit_rate?: number | null;
  /** 本次响应的缓存命中 tokens */
  cache_read_input_tokens?: number | null;
  /** 本次响应的缓存写入 tokens */
  cache_creation_input_tokens?: number | null;
  /** 从头连续未变更 section 的估算 tokens（近似可复用前缀） */
  estimated_cacheable_prefix_tokens?: number | null;
  /** 理论可命中前缀（字节稳定层 tokens 合计） */
  expected_prefix_tokens?: number | null;
}
export interface DiagnosticStep {
  cache_request?: CacheRequest;
  id: string;
  kind: "model" | "tool" | "context" | "hook" | "delivery";
  name: string;
  status: string;
  started_at: number;
  duration_ms: number;
  request_id: string;
  ttft_ms?: number | null;
  arguments?: string;
  preview?: string;
  error?: string;
  mode?: string;
  truncated?: boolean;
  phase?: string;
  operation?: string;
  usage?: { total_input_tokens?: number; completion_tokens?: number; cache_read_input_tokens?: number; cache_observable?: boolean };
  delivery?: { mode?: string; status?: string; scope?: string };
}

export interface DiagnosticRun {
  timing_ms?: Record<string, number>;
  live_checkpoint?: { name: string; elapsed_ms: number };
  id: string;
  scope: string;
  origin_scope: string;
  parent_id: string;
  kind: string;
  trigger: string;
  label: string;
  status: string;
  started_at: number;
  duration_ms: number;
  step_count: number;
  omitted_steps: number;
  error?: string;
  steps: DiagnosticStep[];
  active_steps: DiagnosticStep[];
}

export interface ReplyLatency {
  capacity: number;
  turns: number;
  phases: Record<string, { count: number; p50: number; max: number; p95?: number }>;
}

export interface ConversationDiagnostics {
  reply_latency_ms?: ReplyLatency;
  epoch: string;
  observed_at: number;
  collecting: boolean;
  current_turn_id: string;
  retention: { runs: number; steps_per_run: number; evicted_runs: number };
  matching_runs: number;
  active_run_ids: string[];
  runs: DiagnosticRun[];
  scopes: string[];
  conversations: { scope: string; loaded: boolean; messages: { id: string; role: string; ts: number; preview: string; truncated: boolean }[] }[];
  notes: string[];
}
