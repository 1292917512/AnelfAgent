/** 模型域 API — 供应商 / 模型 / 子代理档案 / 组件凭据 / 本地模型。 */

import { api } from "./client";
import type {
  AccountStatus,
  ApiTypeInfo,
  CreateModelConfig,
  CreateProviderConfig,
  LocalModelAsset,
  LocalModelsStatus,
  ModelConfig,
  ModelInfoResult,
  ModelPriorityItem,
  MediaProtocolInfo,
  ProbeResult,
  ProxyMode,
  ProviderConfig,
  ProviderKeyEntry,
  RemoteModelInfo,
  RouteRecord,
  RoutingSettings,
  SubAgentFacets,
  SubAgentProfile,
  TestChatResult,
  GeneratedThinking,
  UpdateModelConfig,
  UpdateProviderConfig,
} from "@/lib/types";

export const providersApi = {
  account: (pid: string, signal?: AbortSignal) =>
    api.get<AccountStatus>(`/models/providers/${encodeURIComponent(pid)}/account`, { signal, errorFeedback: "local" }),
  accountAction: (pid: string, action: "login" | "cancel" | "logout" | "enable" | "disable" | "resume") =>
    api.post<AccountStatus>(`/models/providers/${encodeURIComponent(pid)}/account/${action}`, {}, { errorFeedback: "local" }),
  list: (signal?: AbortSignal) => api.get<ProviderConfig[]>("/models/providers", { signal }),
  create: (data: CreateProviderConfig) => api.post("/models/providers", data),
  update: (pid: string, data: UpdateProviderConfig) =>
    api.put(`/models/providers/${encodeURIComponent(pid)}`, data),
  remove: (pid: string) => api.delete(`/models/providers/${encodeURIComponent(pid)}`),
  models: (pid: string, signal?: AbortSignal) => api.get<ModelConfig[]>(`/models/providers/${encodeURIComponent(pid)}/models`, { signal, errorFeedback: "local" }),
  createModel: (pid: string, data: CreateModelConfig) =>
    api.post(`/models/providers/${encodeURIComponent(pid)}/models`, data),
  copyModel: (pid: string, sourceId: string, newId: string, model?: string) =>
    api.post<{ id: string }>(`/models/providers/${encodeURIComponent(pid)}/models/copy`,
      { source_id: sourceId, new_id: newId, model }, { errorFeedback: "local" }),
  setModelOrder: (pid: string, expected: string[], modelIds: string[]) =>
    api.put(`/models/providers/${encodeURIComponent(pid)}/model-order`,
      { expected, model_ids: modelIds }, { errorFeedback: "local" }),
  remoteModels: (pid: string) =>
    api.get<{ models: RemoteModelInfo[] }>(`/models/providers/${encodeURIComponent(pid)}/remote-models`),
  modelInfo: (model: string, apiType = "openai") =>
    api.post<ModelInfoResult>("/models/model-info", { model, api_type: apiType }),
  /** 批量查询模型能力信息（litellm 本地表，一次往返） */
  modelInfoBatch: (models: string[], apiType = "openai") =>
    api.post<{ info: Record<string, ModelInfoResult> }>("/models/model-info/batch", { models, api_type: apiType }),
};

// Models

export const modelsApi = {
  routing: (signal?: AbortSignal) =>
    api.get<RoutingSettings>("/models/routing", { signal, errorFeedback: "local" }),
  saveRouting: (data: Pick<RoutingSettings, "policy" | "revision">) =>
    api.put<RoutingSettings>("/models/routing", data, { errorFeedback: "local" }),
  routeHistory: (signal?: AbortSignal) =>
    api.get<{ recent: RouteRecord[] }>("/models/routing/history", { signal, errorFeedback: "local" }),
  get: (id: string) => api.get<ModelConfig>("/models/config/model", { params: { model_id: id } }),
  update: (id: string, data: UpdateModelConfig, revision?: string) =>
    api.put<{ status: string; config_revision?: string }>("/models/config/model",
      revision ? { ...data, expected_revision: revision } : data, { params: { model_id: id } }),
  remove: (id: string) => api.delete("/models/config/model", { params: { model_id: id } }),
  rename: (id: string, newId: string) =>
    api.put<{ ok: boolean }>("/models/config/rename", { new_id: newId }, { params: { model_id: id }, errorFeedback: "local" }),
  setDefault: (modelId: string) => api.put("/models/config/default", { model_id: modelId }),
  priorities: (signal?: AbortSignal) => api.get<Record<string, ModelPriorityItem[]>>("/models/priorities", { signal }),
  setPriority: (modelType: string, modelIds: string[]) =>
    api.put(`/models/priorities/${encodeURIComponent(modelType)}`, { model_ids: modelIds }),
  movePriority: (modelId: string, modelType: string, direction: number) =>
    api.put(`/models/${encodeURIComponent(modelId)}/priority-move/${encodeURIComponent(modelType)}`, { direction }),
  test: (baseUrl: string, apiKey: string, providerId = "", apiType = "openai", proxyMode: ProxyMode = "system") =>
    api.post("/models/test", { base_url: baseUrl, api_key: apiKey, provider_id: providerId, api_type: apiType, proxy_mode: proxyMode }),
  generateThinking: async (modelId: string, options: { regenerate?: boolean; provider_id?: string } = {}) => {
    const { data } = await api.post<({ ok: true } & GeneratedThinking) | { ok: false; error: string }>(
      "/models/test-reasoning", { model_id: modelId, ...options }, { errorFeedback: "local", timeout: 135000 },
    );
    if (!data.ok) throw new Error(data.error);
    return data;
  },
  /** 真实链路对话测试（保存并测试）：draft 为编辑中的模型草稿 */
  testChat: (providerId: string, modelId = "", draft?: UpdateModelConfig) =>
    api.post<TestChatResult>("/models/test-chat", {
      provider_id: providerId,
      model_id: modelId,
      draft,
    }),
  apiTypes: () => api.get<{ api_types: ApiTypeInfo[] }>("/models/api-types"),
  mediaProtocols: () => api.get<{ protocols: MediaProtocolInfo[] }>("/models/media-protocols"),
  modelTypes: () => api.get<{ types: string[] }>("/models/model-types"),
  probe: (baseUrl: string, apiKey: string, model: string, apiType = "openai", providerId = "") =>
    api.post<ProbeResult>("/models/probe", {
      base_url: baseUrl,
      api_key: apiKey,
      model,
      api_type: apiType,
      provider_id: providerId,
    }),
  costMapInfo: () => api.get<{ model_count: number }>("/models/cost-map/info"),
  updateCostMap: () =>
    api.post<{ status: string; model_count: number }>("/models/cost-map/update", {}),
  /** 从磁盘热重载模型配置（手改 llm_clients.json 后无需重启生效） */
  reload: () => api.post<ReloadSummary>("/models/reload"),
};

/** POST /models/reload 的 reconcile 摘要 */
export interface ReloadSummary {
  ok: boolean;
  providers: { added: string[]; removed: string[]; changed: string[] };
  models: { added: string[]; removed: string[]; changed: string[] };
  default_chat: string;
  switched: boolean;
  error?: string;
}

// 子代理统一注册表（内置难度档 + 自定义档案）

export const subAgentsApi = {
  list: () => api.get<{ sub_agents: SubAgentProfile[] }>("/models/sub-agents"),
  create: (data: { name: string; model_id: string; description?: string } & SubAgentFacets) =>
    api.post<{ status: string; message: string }>("/models/sub-agents", data, { errorFeedback: "local" }),
  update: (
    name: string,
    data: { model_id?: string; models?: string[]; description?: string } & SubAgentFacets,
  ) =>
    api.put(`/models/sub-agents/${encodeURIComponent(name)}`, data, { errorFeedback: "local" }),
  remove: (name: string) =>
    api.delete(`/models/sub-agents/${encodeURIComponent(name)}`, { errorFeedback: "local" }),
};

// Tools

export const providerKeysApi = {
  list: (domain = "") =>
    api.get<{ providers: ProviderKeyEntry[] }>("/provider-keys", { params: domain ? { domain } : {} }),
  set: (provider: string, values: Record<string, string>) =>
    api.put<Record<string, unknown>>(`/provider-keys/${encodeURIComponent(provider)}`, { values }),
};

export const localModelsApi = {
  list: () => api.get<LocalModelsStatus>("/local-models"),
  download: (assetId: string) => api.post<LocalModelAsset>(`/local-models/${assetId}/download`, {}),
  remove: (assetId: string) => api.delete<Record<string, unknown>>(`/local-models/${assetId}`),
  installRuntime: (pkg = "onnxruntime") =>
    api.post<Record<string, unknown>>("/local-models/runtime/install", { package: pkg }),
};
