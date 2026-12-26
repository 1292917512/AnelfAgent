import { useTranslation } from "react-i18next";
import type { ModelConfig } from "@/lib/types";
import type { useGenerateThinking } from "@/lib/model-queries";
import { validAutoRounds, type ReasoningSettings } from "@/lib/reply-reasoning";
import { ReasoningEffortSelect } from "@/components/common/ReasoningEffortSelect";
import { Input } from "@/components/ui";
import { GenerateThinking, JevSwitch } from "./ThinkingControls";

export function ReasoningDefaults({ model, value, onChange, saved, generation }: {
  model: Pick<ModelConfig, "id" | "enabled" | "reasoning_levels" | "reasoning_switch_only" | "reasoning_testable">
    & Partial<Pick<ModelConfig, "model_types">>;
  value: ReasoningSettings; onChange: (change: ReasoningSettings) => void;
  saved: boolean; generation?: ReturnType<typeof useGenerateThinking>;
}) {
  const { t } = useTranslation("models");
  const invalid = !validAutoRounds(value.reply_reasoning_auto_rounds);
  return <div className="space-y-3">
    <label className="block space-y-1 text-xs font-medium">
      <span>{t("effortGlobal")}</span>
      <ReasoningEffortSelect model={model} label={t("reasoningEffort")} value={value.reasoning_effort}
        onChange={(reasoning_effort) => onChange({ reasoning_effort })} />
    </label>
    <JevSwitch model={model} value={value.reply_reasoning_auto} onChange={(reply_reasoning_auto) => onChange({ reply_reasoning_auto })} />
    {(value.reply_reasoning_auto || invalid) && (
      <label className="flex items-center justify-between gap-3 text-sm">
        <span>{t("effortRounds")}</span>
        <Input type="number" className="w-20" min={1} step={1} aria-label={t("effortRounds")} aria-invalid={invalid}
          value={value.reply_reasoning_auto_rounds || ""}
          onChange={(event) => onChange({ reply_reasoning_auto_rounds: Number(event.target.value) })} />
      </label>
    )}
    {invalid && <p role="alert" className="text-xs text-danger">{t("effortRoundsInvalid")}</p>}
    {generation && model.model_types?.includes("chat") && <GenerateThinking editor model={model} saved={saved} generation={generation} />}
  </div>;
}
