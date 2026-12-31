import type { DispatchedEffort, ModelPriorityItem, ReplyPreference, UpdateModelConfig } from "@/lib/types";
import { canAccelerate, canAdjustTemperature } from "@/lib/model-availability";

export type ReasoningSettings = Pick<UpdateModelConfig, "reasoning_effort" | "reply_reasoning_auto" | "reply_reasoning_auto_rounds">;

export function validAutoRounds(rounds?: number) {
  return rounds === undefined || (Number.isSafeInteger(rounds) && rounds > 0);
}

export function speedKey(model: ModelPriorityItem) {
  return JSON.stringify([model.id, model.provider_id, model.api_type, model.model, model.speed_scope]);
}

export function temperatureKey(model: ModelPriorityItem) {
  return JSON.stringify([model.id, model.provider_id, model.api_type, model.model, model.temperature_scope]);
}

export function chatPreference(
  model: ModelPriorityItem | undefined, choice?: ReplyPreference["effort"], pinned = false,
  override?: ReplyPreference["speed"], temperature?: number,
): ReplyPreference | undefined {
  if (!model) return;
  const levels = model.supports_reasoning ? model.reasoning_levels ?? [] : [];
  const valid = choice === "session_auto" ? levels.length >= 2 : choice === "model" ? !!levels.length
    : !!choice && choice !== "inherit" && levels.includes(choice);
  const speed = override && canAccelerate(model) &&
    (override === "standard" || model.speed_levels?.includes(override)) ? override : undefined;
  const sampling = temperature != null && Number.isFinite(temperature) && temperature >= 0 &&
    (model.temperature_capability?.exclusive_max ? temperature < 2 : temperature <= 2) && canAdjustTemperature(model);
  if (!pinned && !valid && !speed && !sampling) return;
  return { model_id: model.id, effort: valid && choice ? choice : "inherit",
    ...(sampling ? { temperature, temperature_scope: model.temperature_scope } : {}),
    ...(pinned ? { use_model: true } : {}), ...(speed ? { speed, speed_scope: model.speed_scope } : {}) };
}

export function effortKey(effort: DispatchedEffort) {
  if (effort === "on") return "effortEnabled";
  return effort ? "effort" + effort.charAt(0).toUpperCase() + effort.slice(1) : "effortDefault";
}
