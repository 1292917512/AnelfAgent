import type { ModelAvailability, ModelPriorityItem } from "@/lib/types/models";

export function canSelect(item: ModelAvailability) {
  return !item.availability || item.availability === "ready";
}

/** 服务端声明档位，界面与发送路径同时检查连接状态，避免沿用失效的本地选择。 */
function canAdjustReply(item: ModelPriorityItem) {
  return item.enabled !== false && item.model_enabled !== false && item.provider_enabled !== false &&
    item.account_enabled !== false && item.supports_tools !== false && canSelect(item);
}

export function canAccelerate(item: ModelPriorityItem) {
  return canAdjustReply(item) && !item.speed_manual && !!item.speed_levels?.length;
}

export function canAdjustTemperature(item: ModelPriorityItem) {
  return canAdjustReply(item) && item.temperature_capability?.state === "adjustable";
}
