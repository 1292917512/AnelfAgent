import type { ProxyMode } from "@/lib/types";

export type SshStatus = "disconnected" | "connecting" | "connected" | "error";

export interface SshConnection {
  name: string;
  host: string;
  port: number;
  username: string;
  description: string;
  status: SshStatus;
  auto_connect: boolean;
  proxy_mode: ProxyMode;
  last_error: string;
  connected_at: number;
  last_used_at: number;
  is_default: boolean;
  has_password: boolean;
  has_key: boolean;
}

export interface SshConnectionListResult {
  default: string;
  connections: SshConnection[];
}

export interface SshConnectionCreateRequest {
  name: string;
  host: string;
  port?: number;
  username: string;
  password?: string;
  key_path?: string;
  private_key?: string;
  passphrase?: string;
  description?: string;
}

export interface SshConnectionUpdateRequest {
  name?: string;
  host?: string;
  port?: number;
  username?: string;
  password?: string | null;
  key_path?: string | null;
  private_key?: string | null;
  passphrase?: string | null;
  description?: string;
}

export interface SshExecRequest {
  command: string;
  raw?: boolean;
  timeout?: number;
  work_dir?: string;
  proxy_mode?: ProxyMode;
}

export interface SshExecResult {
  ok: boolean;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  connection: string;
  truncated: boolean;
  work_dir: string;
  requested_work_dir: string;
  work_dir_tracking: boolean;
  login_user: string;
  host: string;
  proxy_mode: ProxyMode;
  elapsed_ms: number;
  error: string | null;
  hint: string | null;
}

export interface SshStatusEvent {
  event: string;
  name: string;
  connection: SshConnection;
}
