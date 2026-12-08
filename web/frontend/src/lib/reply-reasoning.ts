import type { DispatchedEffort, ModelPriorityItem, ReplyPreference, UpdateModelConfig } from "@/lib/types";

export type ReasoningSettings = Pick<UpdateModelConfig, "reasoning_effort" | "reply_reasoning_auto" | "reply_reasoning_auto_rounds">;

export function validAutoRounds(rounds?: number) {
  return rounds === undefined || (Number.isSafeInteger(rounds) && rounds > 0);
}

export function chatPreference(model: ModelPriorityItem | undefined, choice?: ReplyPreference["effort"]): ReplyPreference | undefined {
  if (!model?.supports_reasoning || !model.reasoning_levels?.length || !choice) return;
  if (choice !== "model" && !model.reasoning_levels?.includes(choice)) return;
  return { model_id: model.id, effort: choice };
}

export function effortKey(effort: DispatchedEffort) {
  if (effort === "on") return "effortEnabled";
  return effort ? "effort" + effort.charAt(0).toUpperCase() + effort.slice(1) : "effortDefault";
}
