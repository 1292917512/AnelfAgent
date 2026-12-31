import type { ReasoningEffort } from "./config";
import type { BoostSpeed, ReplySpeed } from "./models";

export type Billing = "metered" | "subscription" | "local";
export interface PurposeRule {
  enabled: boolean;
  models: string[];
  include_remaining: boolean;
  allow_metered_fallback: boolean;
  effort: ReasoningEffort | "";
  temperature?: number | null;
}

export interface ProviderRule {
  billing: Billing | "auto";
  allow_background: boolean;
  accept_fallback: boolean;
}

export interface RoutingPolicy {
  allow_metered_fallback: boolean;
  purposes: Record<string, PurposeRule>;
  providers: Record<string, ProviderRule>;
}

export interface RouteProvider {
  id: string;
  name: string;
  active: boolean;
  fixed: boolean;
  billing: Billing;
}

export interface RoutePurpose {
  id: string;
  background: boolean;
  requires_tools?: boolean;
}

export interface RoutingSettings {
  revision: string;
  policy: RoutingPolicy;
  purposes: RoutePurpose[];
  providers: RouteProvider[];
}

export interface SpeedReport {
  requested_speed?: BoostSpeed;
  actual_speed?: ReplySpeed | "";
  speed_downgraded?: boolean;
}

export interface BuiltinReport {
  builtin_tools?: string[];
  builtin_events?: string[];
  builtin_fallback?: "tool_only" | "empty" | "rejected" | "unsupported" | "turn";
}

export interface ModelRoute extends SpeedReport, BuiltinReport {
  requested: string;
  model_id: string;
  provider_id: string;
  billing: Billing | "";
  fallback: boolean;
}

export interface RouteStep extends Pick<ModelRoute, "model_id" | "provider_id" | "billing">, SpeedReport, BuiltinReport {
  intermediate_tokens?: number;
  outcome: "used" | "failed" | "skipped" | "cancelled";
  reason: string;
  duration_ms: number;
}

export interface RouteRecord extends ModelRoute {
  purpose: string;
  kind: string;
  at: number;
  duration_ms: number;
  effort: string;
  status: "ok" | "failed" | "cancelled";
  steps: RouteStep[];
  reason?: string;
  input_tokens: number | null;
  output_tokens: number | null;
}
