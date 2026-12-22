export type ProxyMode = "system" | "direct" | "proxy";

/** 配置入口的稳定定位契约：注册键、分组或独立配置页面。 */
export type ConfigTarget = { key: string; group?: string } | { group: string; key?: never } | { page: "models" };

export type ReasoningEffort = "off" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max";

/** 实际发出的档位，空字符串代表没有覆盖模型默认值。 */
export type DispatchedEffort = ReasoningEffort | "" | "on" | "custom";

export interface HeartbeatConfig {
  enabled: boolean;
  interval_seconds: number;
  analysis_temperature: number;
  min_conversations_for_analysis: number;
  task_schedules: TaskSchedule[];
}

export type HeartbeatConfigView = HeartbeatConfig & { reload_pending?: boolean };

export type HeartbeatUpdate = Partial<HeartbeatConfig> & {
  base_task_schedules?: TaskSchedule[];
  reset_schedule_counters?: string[];
};

export interface TaskSchedule {
  task_name: string;
  mode: "heartbeat" | "scheduled" | "idle" | "manual";
  every_n_beats?: number;
  beat_count?: number;
  schedule_times?: string[];
  model_id?: string;
  reasoning_effort?: ReasoningEffort | "";
}

export interface HeartbeatStatus {
  enabled: boolean;
  interval_seconds: number;
  total_ticks: number;
  task_count: number;
  schedule_count: number;
  /** 距上次真实思考的秒数（null = 进程启动后尚未思考） */
  last_activity_sec?: number | null;
  /** 是否存在待空闲窗口消费的反思 */
  schedules: (TaskSchedule & {
    task_exists: boolean;
    task_enabled: boolean;
    /** 该调度任务最近一次执行概况（无执行记录时缺省） */
    last_run?: TaskRunSummary | null;
  })[];
}

/** 任务最近一次执行概况 */
export interface TaskRunSummary {
  started_at: number;
  duration_ms: number;
  status: "success" | "no_output" | "error" | string;
  trigger: "heartbeat" | "scheduled" | "idle" | "manual" | string;
}

/** 任务单次执行记录（历史明细） */
export interface TaskExecutionRecord extends TaskRunSummary {
  artifacts?: {
    path: string;
    size: number;
    reference?: string;
    revision?: string;
    current_revision?: string;
    file_state?: import("./memory").MemoryFileState;
    receipts: { scope: string; message_id: string }[];
  }[];
  task_name: string;
  preview: string;
  error: string;
}

export interface TaskConfig {
  name: string;
  display_name: string;
  description: string;
  scope: string;
  enabled: boolean;
  memory_type: string;
  importance: number;
  tags: string[];
  source: string;
  null_keywords: string[];
  tool_tags: string[];
  prompt: string;
  allow_output_tools?: boolean;
  save_result_to_memory?: boolean;
  model_id?: string | null;
  reasoning_effort?: ReasoningEffort | null;
  /** 事件触发（after_reply/context_pressure/delegation_resolved，空/缺省 = 不启用）；
   *  与时间调度正交——事件发生即触发本任务 */
  trigger_event?: string;
  /** 生效截止时间（"YYYY-MM-DD" 或 "YYYY-MM-DD HH:MM"，空/缺省 = 永久有效），到期自动停用 */
  expires_at?: string;
  /** 创建/最近更新时间（epoch 秒，0 = 未知） */
  created_at?: number;
  updated_at?: number;
  folder?: string;
  /** 最近一次执行概况（从未执行时缺省） */
  last_run?: TaskRunSummary | null;
}

// ── Config Meta ────────────────────────────────────────────────

export interface ConfigMetaItem {
  key: string;
  /** 由所属模块声明；旧服务缺省时回退完整描述。 */
  title?: string;
  description: string;
  type: string;
  value: unknown;
  default: unknown;
  editable: boolean;
  options: string[] | null;
  schema?: ConfigFieldSchema | null;
  /** 高级项（折叠到高级区，基础项直接展示） */
  advanced: boolean;
  /** RANGE 类型滑条边界与步进（未声明为 null） */
  min: number | null;
  max: number | null;
  step: number | null;
  /** 单位展示（秒/%/条/分钟…） */
  unit: string;
  /** 条件显示标记（如频道 ws_mode 的 forward/reverse，仅供卡片分组过滤） */
  tag: string;
  related_key?: string;
  source: "mind" | "config_manager";
  value_source: "environment" | "configured" | "default";
  environment_variable: string | null;
}

/**
 * 动态配置袋：app/mind 配置、adapter configs 等由后端 schema 动态驱动的
 * 键值集合（配置表单按 key 读写，前端无法穷举字段）。
 */
export interface ConfigValues {
  [key: string]: unknown;
}

export interface ConfigFieldSchema {
  visible_when?: string;
  type?: string;
  title?: string;
  description?: string;
  default?: unknown;
  enum?: (string | number)[];
  options?: string[];
  minimum?: number;
  maximum?: number;
  minItems?: number;
  maxItems?: number;
  section?: string;
  format?: string;
  $ref?: string;
  $defs?: Record<string, ConfigFieldSchema>;
  items?: ConfigFieldSchema;
  properties?: Record<string, ConfigFieldSchema>;
  required?: string[];
  anyOf?: ConfigFieldSchema[];
}

export interface ConfigMetaGroup {
  group: string;
  items: ConfigMetaItem[];
}

export type ConfigFieldState = Pick<ConfigMetaItem,
  "key" | "value" | "editable" | "environment_variable" | "value_source" | "options"
>;
