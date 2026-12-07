import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useRefreshModels } from "@/lib/model-queries";
import { useTranslation } from "react-i18next";
import { FlaskConical } from "lucide-react";
import { modelsApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import type { ReasoningEffort, ReplyCapabilities } from "@/lib/types";
import { validAutoRounds, type ReasoningSettings } from "@/lib/reply-reasoning";
import { ReasoningEffortOptions, REASONING_EFFORT_VALUES } from "@/components/common/ReasoningEffortSelect";
import { Button, Input, Select, Switch } from "@/components/ui";

type Model = ReplyCapabilities & { id: string; enabled: boolean };

function TestEffort({ model }: { model: Model }) {
  const { t } = useTranslation("models");
  const [effort, setEffort] = useState<ReasoningEffort>("low");
  const refresh = useRefreshModels();
  const test = useMutation({
    mutationFn: async (level: ReasoningEffort) => {
      const { data } = await modelsApi.testReasoning(model.id, level);
      if (!data.ok) throw new Error(data.error || t("effortTestFailed"));
    },
    onSuccess: refresh,
  });
  return <div className="space-y-2">
    <p className="text-xs leading-relaxed text-muted">{t("effortTestHint")}</p>
    <div className="flex items-center gap-2">
      <Select className="flex-1" aria-label={t("effortToTest")} value={effort} disabled={test.isPending}
        onChange={(e) => {
          const level = REASONING_EFFORT_VALUES.find((v) => v === e.target.value);
          if (level) { test.reset(); setEffort(level); }
        }}><ReasoningEffortOptions t={t} /></Select>
      <Button type="button" size="sm" loading={test.isPending} onClick={() => test.mutate(effort)}>
        <FlaskConical size={14} />{t("effortTest")}
      </Button>
    </div>
    {test.isSuccess && <p role="status" className="text-xs text-success">{t("effortTestPassed", { level: effort })}</p>}
    {test.error && <p role="alert" className="break-words text-xs text-danger">{apiErrorMessage(test.error, t("effortTestFailed"))}</p>}
  </div>;
}

export function ReasoningDefaults({ model, value, onChange, saved = true }: {
  model: Model; value: ReasoningSettings; onChange: (change: ReasoningSettings) => void; saved?: boolean;
}) {
  const { t } = useTranslation("models");
  const levels = model.reasoning_levels ?? [];
  const current = value.reasoning_effort ?? "";
  const unknown = current && !levels.some((level) => level === current);
  return <div className="space-y-2">
    <label className="block space-y-1 text-xs font-medium">
      <span>{t("effortGlobal")}</span>
      <Select className="w-full" aria-label={t("reasoningEffort")} value={current}
        onChange={(event) => onChange({ reasoning_effort: event.target.value })}>
        <option value="">{t("effortProviderDefault")}</option>
        {unknown && <option value={current} disabled>{t("effortUnverified", { level: current })}</option>}
        <ReasoningEffortOptions t={t} levels={levels} switchOnly={model.reasoning_switch_only} />
      </Select>
    </label>
    <div className="flex items-center justify-between gap-2 text-sm">
      <span>{t("effortAuto")}</span>
      <Switch label={t("effortAuto")} checked={!!value.reply_reasoning_auto} disabled={levels.length < 2 && !value.reply_reasoning_auto}
        onChange={(reply_reasoning_auto) => onChange({ reply_reasoning_auto })} />
    </div>
    {(value.reply_reasoning_auto || !validAutoRounds(value.reply_reasoning_auto_rounds)) && (
      <label className="flex items-center justify-between gap-3 text-sm">
        <span>{t("effortRounds")}</span>
        <Input type="number" className="w-20" min={1} step={1} aria-label={t("effortRounds")}
          aria-invalid={!validAutoRounds(value.reply_reasoning_auto_rounds)}
          value={value.reply_reasoning_auto_rounds || ""}
          onChange={(event) => onChange({ reply_reasoning_auto_rounds: Number(event.target.value) })} />
      </label>
    )}
    {!validAutoRounds(value.reply_reasoning_auto_rounds) &&
      <p role="alert" className="text-xs text-danger">{t("effortRoundsInvalid")}</p>}
    <p className="text-xs leading-relaxed text-muted">
      {t(levels.length < 2 ? "effortAutoNeedsLevels" : value.reply_reasoning_auto ? "effortAutoHint" : "effortAutoDisabled")}
    </p>
    {!saved || !model.enabled
      ? <p className="text-xs text-warn">{t("effortSaveFirst")}</p>
      : model.reasoning_testable && <TestEffort model={model} />}
  </div>;
}
