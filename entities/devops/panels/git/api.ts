import axios from "axios";
import { api } from "@/lib/api";

export interface GitChange { path: string; index: string; worktree: string; special: boolean }
export interface GitCommit { oid: string; subject: string; timestamp: number }
export interface GitStatus {
  branch: string | null; head: GitCommit | null; upstream: string | null; remote: string | null; upstream_oid: string | null;
  ahead: number | null; behind: number | null; changes: GitChange[];
}
export interface GitPatch { diff: string; binary: boolean; truncated: boolean; additions: number; removals: number }
export type RestoreTarget = "index" | "head";
export interface GitPreview {
  change: GitChange; version: string; head: string | null; staged: GitPatch | null; unstaged: GitPatch | null;
  targets: RestoreTarget[]; removes_file: boolean;
}
export interface CommitFile { path: string; status: string }

const base = "/entity/devops/git";
export const statusKey = ["project-git", "status"] as const;
export const gitApi = {
  status: (signal: AbortSignal) => api.get<GitStatus>(base + "/status", { signal }).then(r => r.data),
  fetch: () => api.post<GitStatus>(base + "/fetch", undefined, { timeout: 60_000, errorFeedback: "local" }).then(r => r.data),
  history: (from: string, tip: string, offset: number, limit: number, signal: AbortSignal) =>
    api.get<GitCommit[]>(base + "/history", { params: { base: from, tip, offset, limit }, signal }).then(r => r.data),
  preview: (path: string, signal: AbortSignal) => api.get<GitPreview>(base + "/preview", { params: { path }, signal }).then(r => r.data),
  restore: (path: string, target: RestoreTarget, version: string) => api.post<{ exists: boolean; refresh_dir: string }>(base + "/restore", { path, target, version }, { errorFeedback: "local" }).then(r => r.data),
  files: (oid: string, signal: AbortSignal) => api.get<CommitFile[]>(base + "/commit/files", { params: { oid }, signal }).then(r => r.data),
  patch: (oid: string, path: string, signal: AbortSignal) => api.get<GitPatch>(base + "/commit/patch", { params: { oid, path }, signal }).then(r => r.data),
};

export function gitErrorKey(error: unknown): string {
  const detail: unknown = axios.isAxiosError(error) ? error.response?.data?.detail : null;
  return typeof detail === "string" ? detail : "unavailable";
}
