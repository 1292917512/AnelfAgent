import { useIsMutating } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { WandSparkles } from "lucide-react";
import type { ReplyCapabilities } from "@/lib/types";
import type { useGenerateThinking } from "@/lib/model-queries";
import { apiErrorMessage } from "@/lib/api/client";
import { Button, Switch } from "@/components/ui";

export function JevSwitch({ model, value, disabled, onChange }: {
  model: ReplyCapabilities; value?: boolean; disabled?: boolean; onChange: (enabled: boolean) => void;
}) {
  const { t } = useTranslation("models");
  const available = (model.reasoning_levels?.length ?? 0) >= 2;
  return <div className="flex items-center justify-between gap-2 text-sm"
    title={t(available ? "effortAutoHint" : "effortAutoNeedsLevels")}>
    <span>{t("effortAuto")}</span>
    <Switch label={t("effortAuto")} checked={available && !!value} disabled={disabled || !available} onChange={onChange} />
  </div>;
}

export function GenerateThinking({ model, generation, editor = false, saved = true }: {
  model: ReplyCapabilities & { id: string; enabled: boolean }; generation: ReturnType<typeof useGenerateThinking>;
  editor?: boolean; saved?: boolean;
}) {
  const { t } = useTranslation("models");
  const pending = useIsMutating({ mutationKey: ["generateThinking", model.id] }) > 0;
  const configured = !!model.reasoning_levels?.length;
  if (configured && !editor) return null;
  if (!model.reasoning_testable) return configured ? null : <p className="text-xs text-muted">{t("effortManualOnly")}</p>;
  return <div className="space-y-1.5">
    <Button size="sm" className={editor ? "" : "w-full"} loading={pending} disabled={!saved || !model.enabled}
      title={t("effortGenerateHint")} onClick={() => generation.mutate(configured)}>
      {!pending && <WandSparkles size={14} />}
      {t(pending ? "effortGenerating" : configured ? "effortRegenerate" : "effortGenerate")}
    </Button>
    {(!saved || !model.enabled) && !configured && <p className="text-xs text-muted">{t("effortSaveFirst")}</p>}
    {generation.isSuccess && editor && saved && <p role="status" className="text-xs text-success">
      {t("effortGenerated", { levels: generation.data.reasoning_levels?.join(" · ") })}
    </p>}
    {generation.error && <p role="alert" className="break-words text-xs text-danger">
      {apiErrorMessage(generation.error, t("effortTestFailed"))}
    </p>}
  </div>;
}
