import type { LogEntry } from "./logs";
import type { MemorySearchHit } from "./memory";

export interface WorkspaceContext {
  active_file: string | null;
  selection: { path: string; ranges: { start_line: number; end_line: number }[]; content: string } | null;
  open_tabs: { label: string; path: string }[];
}

export interface WorkspaceNode {
  name: string;
  path: string;
  type: "dir" | "file";
  size?: number;
  modified: number;
  binary?: boolean;
  /** 目录是否含有可见子项（空目录不显示展开箭头，避免无效请求） */
  has_children?: boolean;
  /** 已加载的子项；目录未加载时为 undefined（配合 has_children 渲染展开箭头） */
  children?: WorkspaceNode[];
}

export interface WorkspaceFile {
  version: string;
  path: string;
  name: string;
  size: number;
  modified: number;
  binary: boolean;
  truncated: boolean;
  content: string;
}

export interface WorkspaceSearchHit {
  path: string;
  name: string;
  match: "name" | "content";
  snippet?: string;
}

export type SearchGroup = "memory" | "logs" | "files" | "conversations";

export interface GlobalSearchResult {
  query: string;
  unavailable?: SearchGroup[];
  memory: MemorySearchHit[];
  logs: LogEntry[];
  files: WorkspaceSearchHit[];
  conversations: { id: number; scope: string; role: string; snippet: string; time: string }[];
}

// ── Skills ─────────────────────────────────────────────────────

export interface SkillMCPStatus {
  name: string;
  configured: boolean | null;
  enabled?: boolean;
  connected?: boolean;
  tool_count?: number;
  activation?: "active" | "sleeping" | "deactivated" | "unavailable" | "on_demand";
}

export interface SkillMCPBindings {
  name: string;
  servers: SkillMCPStatus[];
  available: SkillMCPStatus[];
}

export interface SkillItem {
  name: string;
  description: string;
  trigger_patterns: string[];
  state: "active" | "stale" | "archived";
  use_count: number;
  match_count: number;
  mcp_servers: string[];
  patch_count: number;
  pinned: boolean;
  created_by: string;
  rationale: string;
  merged_into: string;
  /** 向量就绪状态：缓存命中=已嵌入；索引不可用时为 null（不显示） */
  embedded: boolean | null;
  created_at: number;
  last_activity_at: number;
  last_match_at: number;
  content?: string;
}

export interface SkillBuildState {
  state: "idle" | "warming" | "rebuilding";
  embedded: number;
  total: number;
  model: string;
  rebuilding: boolean;
  progress: { done: number; total: number };
  last_rebuild: {
    at: number;
    count: number;
    model: string;
  } | null;
}

export interface SkillLibraryHealth {
  counts: {
    active: number;
    stale: number;
    archived: number;
    pinned: number;
  };
  embedding: {
    embedded: number;
    total: number;
    cache_keys: number;
    model: string;
    /** 模型手动切换后全量重建进行中/待执行 */
    rebuilding: boolean;
  };
  /** 完整构建状态机（Mind 侧索引可用时） */
  build?: SkillBuildState;
  /** 解析失败的技能（严格契约下的脏文件，技能名 → 错误摘要） */
  parse_errors: Record<string, string>;
  capacity_reference: number;
  zero_engagement: string[];
  high_match_low_use: { name: string; match_count: number }[];
  patch_churn: { name: string; patch_count: number }[];
  trigger_collisions: Record<string, string[]>;
}

export type WorkspaceRoot = "workspace" | "project";

export type WorkspaceFileKind = "markdown" | "html" | "csv" | "pdf" | "docx" | "xlsx" | "presentation";

/** 按文件名判断富格式预览类型，不命中返回 null */
