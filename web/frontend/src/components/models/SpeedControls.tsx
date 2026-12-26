import { Zap } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Switch } from "@/components/ui";
import type { BoostSpeed, ReplySpeed, ReplySpeedSettings, SpeedCapabilities, SpeedReport } from "@/lib/types";
import { cn } from "@/lib/utils";

type PickerProps = {
  levels: BoostSpeed[];
  value: ReplySpeed;
  onChange: (value: ReplySpeed) => void;
};

export function SpeedPicker({ levels, value, onChange }: PickerProps) {
  const { t } = useTranslation("models");
  const choices: ReplySpeed[] = ["standard", ...levels];
  return <div className="space-y-2">
    <div role="group" aria-label={t("speed.title")} className="flex gap-1 rounded-xl bg-secondary p-1">
      {choices.map(level => <button type="button" key={level} aria-pressed={value === level}
        onClick={() => onChange(level)}
        className={cn("inline-flex min-h-9 min-w-0 flex-1 items-center justify-center gap-1 rounded-lg px-1 text-xs font-medium transition-colors",
          value === level ? "bg-card text-accent shadow-sm" : "text-muted hover:text-heading")}>
        {level !== "standard" && <Zap aria-hidden size={13} fill={level === "ultrafast" ? "currentColor" : "none"} />}
        {t(`speed.${level}`)}
      </button>)}
    </div>
    <p className="text-xs leading-relaxed text-muted">{t("speed.cost")}</p>
  </div>;
}

export function SpeedDefaults({ model, value, onChange, configure = false }: {
  model: SpeedCapabilities;
  value: ReplySpeedSettings;
  onChange: (patch: ReplySpeedSettings) => void;
  configure?: boolean;
}) {
  const { t } = useTranslation("models");
  const modes = model.speed_configurable ?? [];
  const levels = modes.length ? value.speed_modes ?? model.speed_modes ?? model.speed_levels ?? [] : model.speed_levels ?? [];
  const speed = value.reply_speed ?? model.reply_speed ?? "standard";
  if (model.speed_manual) return <p className="text-xs text-muted">{t("speed.manual")}</p>;
  return <div className="space-y-3">
    {configure && modes.length > 0 && <div className="space-y-2">
      <p className="text-xs leading-relaxed text-muted">{t("speed.custom")}</p>
      {modes.map(mode => {
        const label = t("speed.supports", { mode: t(`speed.${mode}`) });
        return <div key={mode} className="flex items-center justify-between gap-3 text-sm">
          <span>{label}</span>
          <Switch label={label} checked={levels.includes(mode)} onChange={checked => {
            const selected = modes.filter(key => key === mode ? checked : levels.includes(key));
            onChange({ speed_modes: selected, ...(!checked && speed === mode ? { reply_speed: "standard" as const } : {}),
              ...(!selected.length ? { speed_fallback: false } : {}) });
          }} />
        </div>;
      })}
    </div>}
    {levels.length > 0 && <>
      <SpeedPicker levels={levels} value={speed} onChange={reply_speed => onChange({ reply_speed })} />
      <div className="flex items-center justify-between gap-3 text-sm">
        <span>{t("speed.retry")}</span>
        <Switch label={t("speed.retry")} checked={value.speed_fallback ?? model.speed_fallback ?? false}
          onChange={speed_fallback => onChange({ speed_fallback })} />
      </div>
      <p className="text-xs leading-relaxed text-muted">{t("speed.retryHint")}</p>
    </>}
  </div>;
}

export function SpeedReceipt({ report }: { report?: SpeedReport }) {
  const { t } = useTranslation("models");
  if (!report?.requested_speed) return null;
  const requested = t(`speed.${report.requested_speed}`);
  const actual = report.actual_speed && t(`speed.${report.actual_speed}`);
  const label = report.speed_downgraded ? t("speed.retried", { requested, actual: actual || t("speed.unknown") })
    : !actual ? t("speed.unconfirmed", { requested })
    : report.requested_speed === report.actual_speed ? t("speed.confirmed", { actual })
    : t("speed.changed", { requested, actual });
  return <span className={cn("inline-flex items-center gap-1", report.actual_speed === report.requested_speed ? "text-accent" : "text-warn")}>
    <Zap aria-hidden size={12} className="shrink-0" />{label}
  </span>;
}
