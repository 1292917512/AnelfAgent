import { useTranslation } from "react-i18next";
import { ModelDefaultsForm } from "@/components/models/ModelDefaultsForm";
import { ReasoningDefaults } from "@/components/models/ReasoningDefaults";
import { validAutoRounds, type ReasoningSettings } from "@/lib/reply-reasoning";
import type { ModelPriorityItem } from "@/lib/types";

export function GlobalReasoning({ model }: { model: ModelPriorityItem }) {
  const { t } = useTranslation("models");
  return <ModelDefaultsForm<ReasoningSettings> model={model} hint={t("globalEffortHint")} failure={t("effortSaveFailed")}
    valid={draft => validAutoRounds(draft.reply_reasoning_auto_rounds ?? model.reply_reasoning_auto_rounds)}>
    {(draft, patch) => <ReasoningDefaults model={model} saved onChange={patch} value={{
      reasoning_effort: model.reasoning_effort ?? "", reply_reasoning_auto: model.reply_reasoning_auto ?? false,
      reply_reasoning_auto_rounds: model.reply_reasoning_auto_rounds ?? 5, ...draft,
    }} />}
  </ModelDefaultsForm>;
}
