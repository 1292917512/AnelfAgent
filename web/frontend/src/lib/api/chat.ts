/** 聊天域 API — 认证 / 消息 / 子代理委托。 */

import { api } from "./client";
import type {
  ActivityControlResult,
  ApiKeyCreated,
  ApiKeyInfo,
  AuthStatus,
  ChatHistoryMessage,
  ReplyPreference,
  ChatUploadResult,
  DelegationHistoryItem,
  DelegationOverviewItem,
  DelegationProgress,
  RunningDelegation,
  WorkHistoryRecord,
  MemoryMode,
  MessageReceipt,
} from "@/lib/types";
import i18n from "@/i18n";
import type { WorkspaceContext } from "@/lib/types";

export const authApi = {
  check: () => api.get<AuthStatus>("/auth/check"),
  login: (password: string) => api.post("/auth/login", { password }),
  logout: () => api.post("/auth/logout"),
  updatePassword: (newPassword: string) =>
    api.put("/auth/password", { new_password: newPassword }),
  listApiKeys: () => api.get<{ keys: ApiKeyInfo[] }>("/auth/api-keys"),
  createApiKey: (name = "default") =>
    api.post<ApiKeyCreated>("/auth/api-keys", { name }),
  rotateApiKey: (keyId: string) =>
    api.post<ApiKeyCreated>(`/auth/api-keys/${keyId}/rotate`),
  deleteApiKey: (keyId: string) =>
    api.delete<{ status: string }>(`/auth/api-keys/${keyId}`),
};

// ── 类型化 API 方法 ─────────────────────────────────────────────

// Chat

export const chatApi = {
  updateReplyTemperature: (chatId: string, modelId: string, temperature: number | null, scope?: string) =>
    api.patch<{ ok: boolean }>("/chat/reply-preference",
      { chat_id: chatId, model_id: modelId, temperature, temperature_scope: scope },
      { errorFeedback: "local" }),
  updateReplySpeed: (chatId: string, modelId: string, speed?: ReplyPreference["speed"], scope?: string) =>
    api.patch<{ ok: boolean }>("/chat/reply-preference",
      { chat_id: chatId, model_id: modelId, speed: speed ?? null, speed_scope: scope },
      { errorFeedback: "local" }),
  updateReplyReasoning: (chatId: string, modelId: string, effort?: ReplyPreference["effort"]) =>
    api.put<{ ok: boolean }>("/chat/reply-reasoning", { chat_id: chatId, model_id: modelId, effort: effort ?? null }),
  memoryMode: (chatId: string, signal?: AbortSignal) =>
    api.get<MemoryMode>("/chat/memory-mode", { params: { chat_id: chatId }, signal, errorFeedback: "local" }),
  setMemoryMode: (chatId: string, mode: MemoryMode) =>
    api.put<MemoryMode>("/chat/memory-mode", { chat_id: chatId, mode }),
  receipt: (chatId: string, cid: string) =>
    api.get<MessageReceipt>("/chat/receipt", { params: { chat_id: chatId, message_id: cid }, errorFeedback: "local" }),
  workHistory: (chatId: string, signal?: AbortSignal) =>
    api.get<WorkHistoryRecord[]>("/chat/work-history", { params: { chat_id: chatId }, signal }),
  send: (message: string, userId = "web_user", userName?: string, files?: string[], chatId?: string, context?: WorkspaceContext, messageId?: string, reasoning?: ReplyPreference) =>
    api.post<MessageReceipt>("/chat/send", {
      message,
      user_id: userId,
      user_name: userName ?? i18n.t("user", { ns: "chat" }),
      workspace_context: context,
      ...(reasoning ? { reply_reasoning: reasoning } : {}),
      message_id: messageId,
      ...(chatId ? { chat_id: chatId } : {}),
      ...(files?.length ? { files } : {}),
    }, { errorFeedback: "local" }),
  upload: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return api.post<ChatUploadResult>("/chat/upload", form, {
      headers: { "Content-Type": "multipart/form-data" },
    });
  },
  history: (scopeId = "web_user", limit = 40, chatId?: string, beforeId?: number, afterId?: number, signal?: AbortSignal) =>
    api.get<ChatHistoryMessage[]>(`/chat/history`, {
      signal,
      params: {
        scope_id: scopeId, limit,
        ...(chatId ? { chat_id: chatId } : {}),
        ...(beforeId ? { before_id: beforeId } : {}),
        ...(afterId != null ? { after_id: afterId } : {}),
      },
    }),
  /** 换向折叠：fromMessageId 之后的消息折叠出上下文（DB 保留可恢复） */
  fold: (fromMessageId: number, scopeId = "web_user", chatId?: string) =>
    api.post<{ fold_id: number; folded_count: number; summary: string }>("/chat/fold", {
      from_message_id: fromMessageId,
      scope_id: scopeId,
      ...(chatId ? { chat_id: chatId } : {}),
    }),
  unfold: (foldId: number) =>
    api.post<{ ok: boolean }>("/chat/unfold", { fold_id: foldId }),
  folds: (scopeId = "web_user", chatId?: string) =>
    api.get<{ folds: import("@/lib/types").ConversationFold[] }>(`/chat/folds`, {
      params: { scope_id: scopeId, ...(chatId ? { chat_id: chatId } : {}) },
    }),
  chats: (userId = "web_user") =>
    api.get<{ chats: Array<{ chat_id: string; scope_id: string; title: string; last_ts: number; message_count: number }> }>(
      "/chat/chats", { params: { user_id: userId } },
    ),
  botName: () => api.get<{ name: string }>("/chat/bot-name"),
  interrupt: (chatId?: string, messageId?: string) =>
    api.post<ActivityControlResult>(
      "/chat/interrupt", { chat_id: chatId ?? "default", message_id: messageId }, { errorFeedback: "local" },
    ),
  delegations: (chatId?: string) =>
    api.get<{ running: RunningDelegation[] }>(
      "/chat/delegations", { params: { chat_id: chatId ?? "default" } },
    ),
  cancelDelegation: (delegationId: string) =>
    api.post<{ status: string; error?: string }>(`/chat/delegations/${delegationId}/cancel`),
  cancelPlan: (chatId: string, planId: string) =>
    api.post<{ status: string; error?: string }>("/chat/cancel-plan", { chat_id: chatId, plan_id: planId }),
};

// Delegations（全局子代理总览 — Dashboard「子代理」面板）

export const delegationApi = {
  overview: () => api.get<{ running: DelegationOverviewItem[] }>("/delegations/overview"),
  history: (limit = 20) =>
    api.get<{ items: DelegationHistoryItem[] }>("/delegations/history", { params: { limit } }),
  progress: (delegationId: string, tail = 200) =>
    api.get<DelegationProgress>(`/delegations/${delegationId}/progress`, { params: { tail } }),
  steer: (delegationId: string, message: string, mode: "steer" | "after" = "steer") =>
    api.post<{ status: string; error?: string; note?: string }>(
      `/delegations/${delegationId}/steer`, { message, mode },
    ),
  cancel: (delegationId: string) =>
    api.post<{ status: string; error?: string }>(`/delegations/${delegationId}/cancel`),
};

// Status
