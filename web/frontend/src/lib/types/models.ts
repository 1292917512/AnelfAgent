import type { ProxyMode, ReasoningEffort } from "./config";
import type { JsonObject } from "./json";

export interface AccountProvider {
  title: string;
  usage_scope?: string;
  disconnect_help_url?: string;
  usage_url: string;
  features: string[];
  builtin_tools?: string[];
  protocol: string;
}

export interface AccountStatus {
  pending: boolean;
  signed_in: boolean;
  account: string;
  authorized: boolean;
  paused: boolean;
  until: number;
  error: string;
  revoked?: boolean;
}

export interface ProviderConfig {
  provider_enabled?: boolean;
  account?: AccountProvider;
  account_enabled?: boolean;
  id: string;
  name: string;
  base_url: string;
  api_key: string;
  api_type: string;
  proxy_mode: ProxyMode;
  media_protocol: string;
  model_count: number;
}

export type BoostSpeed = "fast" | "ultrafast";
export type ReplySpeed = "standard" | BoostSpeed;

export interface ReplySpeedSettings {
  reply_speed?: ReplySpeed;
  speed_fallback?: boolean;
  speed_modes?: BoostSpeed[];
}

export interface SpeedCapabilities extends ReplySpeedSettings {
  speed_scope?: string;
  speed_levels?: BoostSpeed[];
  speed_configurable?: BoostSpeed[];
  speed_manual?: boolean;
}

export type TemperatureMode = "auto" | "adjustable" | "disabled";

export interface TemperatureCapability {
  state: "adjustable" | "unknown" | "fixed" | "manual" | "unavailable" | "disabled" | "rejected";
  configurable: boolean;
  thinking_min: number;
  exclusive_max: boolean;
  fixed: number | null;
}

export interface ReplyCapabilities {
  temperature_capability?: TemperatureCapability;
  temperature_scope?: string;
  config_revision?: string;
  reasoning_levels?: ReasoningEffort[];
  reasoning_testable?: boolean;
  reasoning_switch_only?: boolean;
  reply_reasoning_auto?: boolean;
  reply_reasoning_auto_rounds?: number;
}

export interface GeneratedThinking extends ReplyCapabilities {
  thinking: JsonObject;
  reply_reasoning_auto: boolean;
}

export interface ModelAvailability {
  availability?: "ready" | "disabled" | "provider_off" | "paused" | "signed_out" | "authorization" | "credentials_error";
  paused_until?: number;
}

export interface ModelConfig extends ReplyCapabilities, ModelAvailability, SpeedCapabilities {
  id: string;
  name: string;
  model: string;
  model_types: string[];
  media_protocol_override?: string | null;
  supports_vision: boolean;
  /** 视频理解能力（端点接受 video block）；视频识别链按此优先投送 */
  supports_video: boolean;
  supports_tools: boolean;
  supports_forced_tool_choice: boolean;
  vision_format: string;
  supports_reasoning: boolean;
  /** 每模型专属思考等级（off/minimal/low/medium/high/xhigh/max）；空串/缺省 = 不主动下发，由调用方按次注入 */
  reasoning_effort?: string;
  /** 思考下发契约（供应商无关）：param 目标字段 / map 档位映射 / on 开启值 / off 关闭值；空 = 由模型决定 */
  thinking?: JsonObject;
  /** null = 不下发，由 provider/SDK 按模型默认决定 */
  temperature: number | null;
  temperature_mode?: TemperatureMode;
  /** null = 不下发，由 provider/SDK 按模型默认决定 */
  top_p: number | null;
  /** null = 不主动限制，由 provider/SDK 按模型默认决定 */
  max_tokens: number | null;
  frequency_penalty: number;
  presence_penalty: number;
  timeout: number;
  request_params: JsonObject;
  extra_body: JsonObject;
  /** 自定义请求头（最后应用到 HTTP 请求，可覆盖鉴权头） */
  extra_headers: Record<string, string>;
  chat_protocol: "chat_completions" | "responses" | "auto";
  cache_system_prompt?: boolean;
  /** 供应商内置工具声明（服务端执行，如 web_search）；与本地同名工具冲突时内置优先 */
  builtin_tools: Array<string | JsonObject>;
  is_default: boolean;
  /** 启用开关：禁用后不参与任何自动选择/回退/默认 */
  enabled: boolean;
  input_cost: number | null;
  output_cost: number | null;
  context_window: number | null;
}

export type CreateProviderConfig = Omit<ProviderConfig, "model_count">;
export type UpdateProviderConfig = Partial<Omit<CreateProviderConfig, "id">> & { clear_api_key?: boolean };
export type CreateModelConfig = { id: string } & Partial<
  Omit<ModelConfig, "id" | "name" | "is_default" | "input_cost" | "output_cost"
    | "speed_levels" | "speed_configurable" | "speed_manual" | "speed_scope" | "config_revision"
    | "temperature_capability" | "temperature_scope">
>;
export type UpdateModelConfig = Partial<Omit<CreateModelConfig, "id">>;

export interface ModelPriorityItem extends ReplyCapabilities, ModelAvailability, SpeedCapabilities {
  temperature?: number | null;
  reply_temperature?: number | null;
  is_reply_default?: boolean;
  reply_effort?: ReasoningEffort | "";
  model_enabled?: boolean;
  provider_enabled?: boolean;
  external_credentials?: boolean;
  account?: AccountProvider;
  account_enabled?: boolean;
  id: string;
  model: string;
  provider_id: string;
  provider_name: string;
  is_default: boolean;
  enabled: boolean;
  supports_vision: boolean;
  supports_tools: boolean;
  supports_reasoning: boolean;
  reasoning_effort?: string;
  api_type: string;
  input_cost: number | null;
  output_cost: number | null;
  context_window: number | null;
}

/**
 * 子代理统一档案：模型面（有序候选池）+ 执行面（专职守则/工具面/输出契约）。
 * 内置难度档（easy/medium/hard，tier 1-3）是 delegate_task.difficulty 的映射目标，
 * 恒为纯模型池；自定义档案（tier 0）经 agent_name 直指，可携带执行面。
 */
export interface SubAgentProfile {
  name: string;
  models: string[];
  description: string;
  /** 难度挡位：0 = 自定义档案；1/2/3 = 内置难度档 */
  tier: number;
  builtin: boolean;
  /** 专职守则（执行契约，注入子代理 reflect 上下文；空 = 通用模板） */
  instructions: string;
  /** reflect 工具选择器（空数组 = 默认 heartbeat 常态集） */
  tool_tags: string[];
  /** 追加屏蔽的工具名 */
  blocked_tools: string[];
  /** 结构化产出契约（JSON object；null = 自由文本总结） */
  output_schema: JsonObject | null;
  /** 池内首个可用模型（池空/全不可用时为 null） */
  first_available: string | null;
  /** 池内存在已删除的模型引用 */
  model_missing: boolean;
  /** 池内是否存在可用模型 */
  model_enabled: boolean;
}

/** 子代理档案执行面（创建/更新请求的可选字段） */
export interface SubAgentFacets {
  instructions?: string;
  tool_tags?: string[];
  blocked_tools?: string[];
  output_schema?: JsonObject | null;
}

// ── Models (inline from api.ts) ────────────────────────────────

export interface RemoteModelInfo {
  suggested_id?: string;
  display_name?: string;
  settings?: UpdateModelConfig;
  id: string;
  owned_by: string;
  created: number | null;
  already_added: boolean;
}

export interface ModelInfoResult {
  found: boolean;
  model_types?: string[];
  max_output_tokens?: number;
  max_input_tokens?: number;
  supports_vision?: boolean;
  supports_tools?: boolean;
  input_cost_per_token?: number | null;
  output_cost_per_token?: number | null;
}

export interface ProbeResult {
  error?: string;
  supports_vision?: boolean;
  supports_tools?: boolean;
  vision_format?: string;
}

/** 真实链路对话测试结果（保存并测试） */
export interface TestChatResult {
  ok: boolean;
  error?: string;
  /** 首字延迟（毫秒） */
  ttft_ms?: number;
  /** 总耗时（毫秒） */
  total_ms?: number;
  output_tokens?: number;
  /** 端点未返回 usage 时为本地估算值 */
  tokens_estimated?: boolean;
  reply_preview?: string;
}

/** api_type 元信息（GET /models/api-types，前端不再硬编码列表） */
export interface ApiTypeInfo {
  auth?: "account" | "api_key";
  billing?: "subscription" | "metered";
  external_credentials?: boolean;
  account?: AccountProvider;
  value: string;
  group: "common" | "other";
  default_base_url: string;
}

/** 媒体协议元信息（GET /models/media-protocols，运行时注册表为唯一来源） */
export interface MediaProtocolInfo {
  value: string;
  capabilities: string[];
}

export interface LocalModelAsset {
  id: string;
  name: string;
  filename: string;
  version: string;
  license: string;
  description: string;
  url: string;
  path: string;
  size_bytes: number;
  runtime_ready: boolean;
  pip_requires: string;
  status: "ready" | "missing" | "downloading" | "verifying" | "error";
  phase?: "connecting" | "fetching";
  received?: number;
  total?: number;
  error?: string;
}

export interface LocalModelsStatus {
  models: LocalModelAsset[];
  dir: string;
  runtime: { installed: boolean; version: string };
}

export interface ProviderKeyField {
  key: string;
  label?: string;
  value: string;
  configured: boolean;
  secret: boolean;
  multiline: boolean;
  required: boolean;
}

export interface ProviderKeyEntry {
  name: string;
  domain: string;
  title: string;
  description: string;
  fields: ProviderKeyField[];
  owner: string;
  owner_title?: string;
  domains: string[];
  destination: string;
  editor: string;
  configured: boolean | null;
  unregistered?: boolean;
}
