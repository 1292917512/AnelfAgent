/** 页面首次使用时加载，构建和运行时共用分组。跨页组件需显式声明使用的命名空间。 */
const groups = {
  memory: ["memory", "graph"],
  management: ["appconfig", "approvals", "channels", "entities", "heartbeat", "mcp", "personas", "tags", "workflow"],
  capabilities: ["capabilities", "data", "retrieval", "sound", "vision"],
};

export const pageLocales = new Map(Object.entries(groups).flatMap(([group, names]) =>
  names.map((name) => [name, group] as const)));
