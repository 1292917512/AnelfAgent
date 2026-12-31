import { ArrowDown, ArrowUp, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { ReasoningEffortSelect } from "@/components/common/ReasoningEffortSelect";
import { Availability } from "@/components/models/Availability";
import { ModelSelect, usePriorities } from "@/components/models/ModelSelect";
import { TemperatureControl } from "@/components/models/TemperatureControl";
import { Button, Switch } from "@/components/ui";
import type { ModelPriorityItem, PurposeRule, RoutePurpose, RoutingPolicy } from "@/lib/types";
import { reorder } from "./rules";

export function PurposeFields({ purpose, policy, value, onChange }: {
  purpose: RoutePurpose; policy: RoutingPolicy; value: PurposeRule; onChange: (rule: PurposeRule) => void;
}) {
  const { t } = useTranslation("models");
  const rows = usePriorities().data?.chat ?? [];
  const find = (id: string) => rows.find(item => item.id === id);
  const suitable = (item: ModelPriorityItem) => (!purpose.requires_tools || item.supports_tools)
    && (!purpose.background || policy.providers[item.provider_id]?.allow_background !== false);
  const first = value.models.map(find).find(item => item?.enabled && suitable(item))
    ?? (value.include_remaining ? rows.find(item => item.is_default && item.enabled && suitable(item)) : undefined);
  const update = (change: Partial<PurposeRule>) => onChange({ ...value, ...change });
  const unsupported = value.effort && !first?.reasoning_levels?.includes(value.effort);

  return <>
    <div className="flex items-center justify-between gap-2 text-sm font-medium">
      {t("routing.enableRule")}
      <Switch label={t("routing.enableRule")} checked={value.enabled} onChange={enabled => update({ enabled })} />
    </div>
    {!value.enabled && <p className="text-xs text-muted">{t("routing.pausedRule")}</p>}
    <div className="space-y-2">
      <div className="text-xs font-medium text-muted">{t("routing.order")}</div>
      <ol className="space-y-1.5">
        {value.models.map((id, index) => {
          const row = find(id);
          return <li key={id} className="flex min-w-0 items-center gap-1 rounded-lg border border-border bg-elevated py-1 pl-2 pr-1">
            <span className="w-5 shrink-0 text-center text-xs font-medium tabular-nums text-muted">{index + 1}</span>
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm font-medium" title={id}>{id}</span>
              {!row?.enabled || !suitable(row) ? <span className="block text-xs text-warn">{t("routing.excluded")}</span>
                : <Availability item={row} />}
            </span>
            {([-1, 1] as const).map(direction => <Button variant="ghost" size="icon" key={direction}
              aria-label={t(direction === -1 ? "routing.moveUp" : "routing.moveDown", { id })}
              disabled={index + direction < 0 || index + direction >= value.models.length}
              onClick={() => update({ models: reorder(value.models, index, direction) })}>
              {direction === -1 ? <ArrowUp size={14} /> : <ArrowDown size={14} />}
            </Button>)}
            <Button variant="ghost" size="icon" aria-label={t("routing.remove", { id })}
              onClick={() => update({ models: value.models.filter(item => item !== id) })}><X size={15} /></Button>
          </li>;
        })}
      </ol>
      <ModelSelect allowPin={false} showDefaultWhenEmpty={false}
        placeholder={t("routing.add")} label={t("routing.add")} accepts={item => suitable(item) && !value.models.includes(item.id)}
        onChange={id => update({ models: [...value.models, id] })} />
      <p className="text-xs leading-relaxed text-muted">{t("routing.orderHint")}</p>
    </div>
    <div className="flex items-center justify-between gap-2 text-sm">
      {t("routing.remaining")}
      <Switch checked={value.include_remaining} label={t("routing.remaining")} onChange={include_remaining => update({ include_remaining })} />
    </div>
    {!value.include_remaining && !first && value.enabled && <p role="alert" className="text-xs text-warn">{t("routing.emptyPool")}</p>}
    <div className="flex items-center justify-between gap-2 text-sm">
      {t("routing.allowMetered")}
      <Switch checked={policy.allow_metered_fallback && value.allow_metered_fallback} disabled={!policy.allow_metered_fallback}
        label={t("routing.allowMetered")} onChange={allow_metered_fallback => update({ allow_metered_fallback })} />
    </div>
    {!policy.allow_metered_fallback && <p className="text-xs text-muted">{t("routing.globalBlock")}</p>}
    <div className="space-y-1.5">
      <div className="text-xs font-medium text-muted">{t("routing.effort")}</div>
      <ReasoningEffortSelect model={first} label={t("routing.effort")} value={value.effort}
        placeholder={t("routing.inheritEffort")} onChange={effort => update({ effort })} />
      {unsupported && <div className="flex items-center justify-between gap-2 text-xs text-warn">
        {t("routing.unsupported", { value: value.effort })}
        <Button size="sm" onClick={() => update({ effort: "" })}>{t("routing.clearEffort")}</Button>
      </div>}
      <p className="text-xs leading-relaxed text-muted">{t("routing.effortHint")}</p>
    </div>
    <div className="space-y-1 border-t border-border pt-3">
      <TemperatureControl label={t("sampling.purpose")} value={value.temperature} reset={t("sampling.follow")}
        onChange={temperature => update({ temperature })} />
      <p className="text-xs leading-relaxed text-muted">{t("sampling.ruleHint")}</p>
      {value.temperature != null && first && first.temperature_capability?.state !== "adjustable" &&
        <p className="text-xs text-warn">{t("sampling.skipped", { model: first.id })}</p>}
      {value.temperature === 2 && first?.temperature_capability?.exclusive_max &&
        <p className="text-xs text-warn">{t("sampling.exclusive")}</p>}
    </div>
  </>;
}
