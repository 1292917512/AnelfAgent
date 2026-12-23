import axios from "axios";

declare module "axios" {
  interface AxiosRequestConfig {
    /** 局部反馈由调用方负责，其他写请求沿用全局错误提示。 */
    errorFeedback?: "global" | "local";
  }
}

export const api = axios.create({
  baseURL: "/api", timeout: 30_000, headers: { "Content-Type": "application/json" },
});

// 可取消的读取等到当前调用栈结束再由 Axios 检查 signal。
// 同一轮渲染内已卸载的视图不会留下无用请求，写入仍按调用顺序立即发出。
api.interceptors.request.use((config) => config, undefined, {
  synchronous: false,
  runWhen: ({ method, signal }) => method === "get" && !!signal,
});

export type ApiErrorHandler = (error: unknown) => void;
let onError: ApiErrorHandler | null = null;
let onUnauthorized: (() => void) | null = null;

export function setApiErrorHandler(handler: ApiErrorHandler | null): void { onError = handler; }
export function setUnauthorizedHandler(handler: (() => void) | null): void { onUnauthorized = handler; }
export function warnApiError(error: unknown): void { if (!axios.isCancel(error)) console.warn("[API]", error); }

api.interceptors.response.use((response) => response, (error: unknown) => {
  if (axios.isAxiosError(error) && error.response?.status === 401 && !error.config?.url?.startsWith("/auth/")) {
    onUnauthorized?.();
  }
  if (!axios.isCancel(error) && axios.isAxiosError(error) && error.config?.errorFeedback !== "local"
    && !["get", "head"].includes(error.config?.method ?? "get")) onError?.(error);
  return Promise.reject(error);
});

export function isApiConflict(error: unknown): boolean {
  return axios.isAxiosError(error) && error.response?.status === 409;
}

function detailMessage(value: unknown): string | undefined {
  if (typeof value === "string" && value.trim()) return value;
  if (Array.isArray(value)) {
    const messages = value.map(detailMessage).filter((message): message is string => Boolean(message));
    return messages.length ? messages.join("; ") : undefined;
  }
  if (value && typeof value === "object") {
    if ("msg" in value) return detailMessage(value.msg);
    if ("message" in value) return detailMessage(value.message);
  }
  return undefined;
}

export function apiErrorMessage(error: unknown, fallback: string): string {
  if (axios.isAxiosError<unknown>(error)) {
    const data = error.response?.data;
    if (data && typeof data === "object") {
      if ("detail" in data) { const message = detailMessage(data.detail); if (message) return message; }
      if ("error" in data) { const message = detailMessage(data.error); if (message) return message; }
    }
  }
  return error instanceof Error && error.message ? error.message : fallback;
}

export default api;
