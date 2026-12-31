export interface AgentStatusResponse {
  ready: boolean;
  status?: {
    status: string;
    mind_phase: string;
    uptime: number;
    message_count: number;
    error_count: number;
    last_message_time: number;
    last_error: string;
    queue_size: number;
    pending_sessions?: number;
    inbox_at?: number;
    inbox_revision?: number;
    oldest_direct_wait_seconds?: number;
    oldest_unseen_seconds?: number;
  } | null;
}

/** Python 环境面板读取的宿主和包管理器状态。 */
export interface PythonStatus {
  current_python?: {
    python_path: string;
    python_version: string;
    pip_available: boolean;
    pip_version?: string | null;
    venv_active: boolean;
    venv_path?: string | null;
    site_packages?: string | null;
    managed_by: string;
  };
  uv_info?: { installed: boolean; version?: string | null };
  conda_info?: { installed: boolean; version?: string | null };
}

export interface PipMirrorInfo {
  pip_available?: boolean;
  index_url?: string | null;
  current_mirror?: string | null;
  index_disabled?: boolean | null;
  index_source?: "environment" | "install" | "global" | "default" | null;
}

/** 已安装 Python 包（GET /system/python/packages） */
export interface PythonPackage {
  name: string;
  version: string;
}

export interface DevTool {
  name: string;
  installed: boolean;
  version?: string;
  path?: string;
  install_url?: string;
}

export interface SystemInfo {
  system: {
    os: string;
    os_release: string;
    architecture: string;
    processor: string;
    user: string;
    home: string;
    shell: string;
    command_shell?: string;
    terminal_shell?: string | null;
    cpu_logical?: number | null;
    cpu_physical?: number | null;
    memory_total_gb?: number;
    memory_used_gb?: number;
    disk_total_gb?: number;
    disk_used_gb?: number;
  };
  python: {
    version: string;
    implementation: string;
    executable: string;
    in_venv: boolean;
    venv_path: string | null;
  };
  tools: DevTool[];
}

export interface PendingConversation {
  scope: string;
  preview: string;
  adapter_key: string;
  state?: "pending" | "presenting" | "preview" | "seen" | "deferred" | "activity";
  kind?: "direct" | "mention" | "activity";
  unread?: number;
  direct_count?: number;
  waiting_seconds?: number;
  unhandled_seconds?: number;
  unseen_seconds?: number;
  first_shown_seconds?: number | null;
}

export interface ThinkingSnapshot {
  tool_recall?: { name: string; count: number }[];
  tool_recall_top_n?: number;
  tag_activated_tools?: string[];
  inbox_at?: number;
  inbox_revision?: number;
  attention?: { scope: string; task_name?: string; state: "active" | "paused"; elapsed_seconds: number; selected: string[] }[];
  pending_messages?: PendingConversation[];
  general_tasks?: { type: string; scope: string; preview: string }[];
  pending_analysis_count?: number;
  short_term_memory_count?: number;
  short_term_memory_max?: number;
  discovered_tools?: string[];
}

export interface RuntimeComponents {
  ready: boolean;
  error?: string;
  llm?: { impl: string; model?: string | null };
  storage?: { impl: string; sqlite: string };
  tools?: { enabled: number; total: number; by_source: Record<string, number> };
  persona_prompts?: number;
  short_term_memory?: number;
}
