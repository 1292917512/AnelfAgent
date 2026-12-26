import type { ProviderRule, PurposeRule, RouteProvider, RoutePurpose, RoutingPolicy, RoutingSettings } from "@/lib/types";

export const defaultProvider: ProviderRule = { billing: "auto", allow_background: true, accept_fallback: true };
export const defaultPurpose: PurposeRule = { enabled: true, models: [], include_remaining: true, allow_metered_fallback: true, effort: "" };

export type RuleTarget = { settings: RoutingSettings } & (
  | { type: "purposes"; item: RoutePurpose }
  | { type: "providers"; item: RouteProvider }
);

export function reviseRule<T extends keyof Pick<RoutingPolicy, "purposes" | "providers">>(
  policy: RoutingPolicy, type: T, id: string, rule?: RoutingPolicy[T][string],
): RoutingPolicy {
  const group = { ...policy[type] };
  if (rule) group[id] = rule;
  else delete group[id];
  return { ...policy, [type]: group };
}

export function reorder(ids: string[], index: number, direction: number): string[] {
  const copy = [...ids];
  const next = index + direction;
  const id = copy[index];
  if (id === undefined || next < 0 || next >= ids.length) return ids;
  copy.splice(index, 1);
  copy.splice(next, 0, id);
  return copy;
}
