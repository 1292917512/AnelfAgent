import { describe, expect, it } from "vitest";
import type { ModelPriorityItem } from "@/lib/types";
import { canAccelerate } from "./model-availability";
import { chatPreference, speedKey, temperatureKey } from "./reply-reasoning";

const model: ModelPriorityItem = {
  id: "main", provider_id: "account", provider_name: "Account", model: "remote", api_type: "declared",
  enabled: true, is_default: true, supports_vision: true, supports_reasoning: true, supports_tools: true,
  reasoning_levels: ["low", "high"], speed_levels: ["fast"], speed_fallback: true, availability: "ready",
  input_cost: null, output_cost: null, context_window: null,
};

it("keeps zero distinct from inheritance and drops stale temperature overrides", () => {
  const current: ModelPriorityItem = { ...model, temperature_scope: "a", temperature_capability: {
    state: "adjustable", configurable: false, thinking_min: 0, exclusive_max: false, fixed: null,
  } };
  expect(chatPreference(current)).toBeUndefined();
  expect(chatPreference(current, "high", false, "fast", 0)).toEqual({
    model_id: "main", speed: "fast", effort: "high", temperature: 0, temperature_scope: "a",
  });
  expect(chatPreference(current, undefined, false, undefined, 0)?.effort).toBe("inherit");
  for (const temperature of [-1, NaN, 2.1]) expect(chatPreference(current, undefined, false, undefined, temperature)).toBeUndefined();
  expect(chatPreference(model, undefined, false, undefined, 1)).toBeUndefined();
  expect(chatPreference({ ...current, enabled: false }, undefined, false, undefined, 1)).toBeUndefined();
  expect(temperatureKey(current)).not.toBe(temperatureKey({ ...current, temperature_scope: "b" }));
  expect(temperatureKey(current)).toBe(temperatureKey({ ...current, temperature: 0.5 }));
});

describe("speed follows active model capabilities", () => {
  it.each<ModelPriorityItem["availability"]>(["disabled", "provider_off", "paused", "signed_out", "authorization", "credentials_error"])(
    "discards a stale speed override for %s", availability => {
      const current = { ...model, availability };
      expect(canAccelerate(current)).toBe(false);
      expect(chatPreference(current, "high", true, "fast")).toEqual({ model_id: "main", use_model: true, effort: "high" });
    },
  );
  it.each<Partial<ModelPriorityItem>>([{ enabled: false }, { provider_enabled: false }, { account_enabled: false },
    { model_enabled: false }, { supports_tools: false }, { speed_manual: true }, { speed_levels: [] }, { speed_levels: undefined }])(
    "does not infer support from the model name or send settings for %j", overrides => {
      const current = { ...model, ...overrides };
      expect(canAccelerate(current)).toBe(false);
      expect(chatPreference(current, undefined, false, "fast")).toBeUndefined();
    },
  );
  it("keeps explicit Standard distinct from inheriting and leaves thinking independent", () => {
    expect(chatPreference(model)).toBeUndefined();
    expect(chatPreference(model, undefined, false, "ultrafast")).toBeUndefined();
    expect(chatPreference(model, undefined, false, "standard")).toEqual({ model_id: "main", effort: "inherit", speed: "standard" });
    expect(chatPreference(model, "low", false, "fast")).toEqual({ model_id: "main", effort: "low", speed: "fast" });
    expect(chatPreference(model, "max", true, "fast")).toEqual({ model_id: "main", effort: "inherit", use_model: true, speed: "fast" });
  });
  it("scopes a selection to the local model, remote model and provider", () => {
    const scoped = { ...model, speed_scope: "connection-version" };
    expect(chatPreference(scoped, "low", false, "fast")?.speed_scope).toBe("connection-version");
    expect(speedKey({ ...scoped, config_revision: "changed" })).toBe(speedKey(scoped));
    for (const prop of ["id", "model", "api_type", "provider_id", "speed_scope"]) {
      expect(speedKey({ ...model, [prop]: "changed" })).not.toBe(speedKey(model));
    }
  });
});
