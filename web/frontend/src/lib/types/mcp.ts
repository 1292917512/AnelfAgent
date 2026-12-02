export type MCPTransport = "stdio" | "streamable_http" | "sse";

export interface MCPServer {
  name: string;
  /** 展示用地址（stdio 为命令），后端已脱敏 */
  url: string;
  transport: MCPTransport | string;
  enabled: boolean;
  connected: boolean;
  tool_count: number;
  tools: string[];
  last_error: string;
  /** 常驻开关：工具组不沉睡、始终出现在 schema */
  stay_awake?: boolean;
  /** 当前生效的沉睡状态（策略求值结果） */
  sleeping?: boolean;
  /** 来源插件名（插件带入的 server 非空） */
  plugin?: string;
  /** channel-only：握手成功但不提供 MCP 工具（通道型插件） */
  channel_only?: boolean;
}

/** MCP server 完整配置（创建/编辑共用，字段均可选） */
export interface MCPServerConfig {
  url?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  headers?: Record<string, string>;
  transport?: MCPTransport;
  enabled?: boolean;
  timeout?: number;
  sse_read_timeout?: number;
  max_sse_event_size?: number;
  call_timeout?: number;
}

/** 缺省保留，null 删除字段；空对象用于清空 env / headers。 */
export type MCPServerPatch = { [K in keyof MCPServerConfig]?: MCPServerConfig[K] | null };

export interface MCPToolParam {
  name: string;
  description: string;
  type: string;
  required: boolean;
  enum: string[] | null;
}

export interface MCPToolInfo {
  name: string;
  description: string;
  params: MCPToolParam[];
}

export interface MCPToggleResult {
  success: boolean;
  message: string;
  /** 切换后的启用状态（enabled=false 时 connected 恒为 false） */
  enabled?: boolean;
  /** 启用后是否实际连上（目标暂不可达时为 false，启用已落盘） */
  connected?: boolean;
  tool_count?: number;
}
