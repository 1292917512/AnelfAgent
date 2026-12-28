export interface AdapterInfo {
  key: string;
  name: string;
  status: string;
  status_display: string;
  detail?: string;
  ws_mode?: string;
  ws_connected?: boolean;
  online?: boolean;
  self_id?: string;
  bot_name?: string;
  bot_open_id?: string;
  app_id_tail?: string;
  capabilities: string[];
}

export interface AdapterListResult {
  ready: boolean;
  adapters: AdapterInfo[];
}

export interface ChannelSelfInfo {
  user_id: string;
  user_name: string;
  platform: string;
}

export interface ChannelTestHealthResult {
  ready: boolean;
  running?: boolean;
  status?: string;
  detail?: string;
  capabilities?: string[];
  healthy?: boolean;
  health_detail?: string;
  inbox?: {
    retrying: number;
    last_processed_at?: number | null;
    last_receipt_at?: number | null;
    awaiting_receipt?: number;
  };
  latency_ms?: number | null;
  last_error?: string | null;
  self_info?: ChannelSelfInfo;
  error?: string;
}

export interface ChannelTestSendResult {
  ready: boolean;
  success: boolean;
  chat_id?: string;
  channel_id?: string;
  relay_from?: string;
  resolved_target_id?: string;
  resolved_channel_type?: "private" | "group";
  session_id?: string;
  outcome?: string;
  status?: string;
  warning?: string;
  message_ids?: string[];
  message_id?: string | null;
  error?: string;
}

export interface ChannelToolParam {
  name: string;
  type: string;
  required: boolean;
  description: string;
}

export interface ChannelToolInfo {
  name: string;
  description: string;
  /** 是否跨频道共享的公共能力接口（开关仅按频道生效） */
  common: boolean;
  sensitive: boolean;
  enabled: boolean;
  globally_enabled: boolean;
  supporting_channels?: string[];
  params: ChannelToolParam[];
}

export interface ChannelToolsResult {
  ready: boolean;
  running?: boolean;
  tools: ChannelToolInfo[];
}

export interface ChannelToolToggleResult {
  name: string;
  enabled: boolean;
  common: boolean;
}

export interface ChannelToolTestResult {
  ready: boolean;
  success: boolean;
  result?: string;
  latency_ms?: number;
  error?: string;
}
