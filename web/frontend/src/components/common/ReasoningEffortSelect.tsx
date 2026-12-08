import { useTranslation } from "react-i18next";
import type { ReasoningEffort, ReplyCapabilities } from "@/lib/types";
import { Select } from "@/components/ui";
import { effortKey } from "@/lib/reply-reasoning";
import { usePriorities } from "@/components/models/ModelSelect";

/** 选择器与实际出站目标一致。指定模型不可用时不借用其他模型的协约。 */
export function useEffortModel(modelId?: string | null, type = "chat") {
  const models = usePriorities().data?.[type]?.filter((item) => item.enabled !== false);
  return modelId ? models?.find((item) => item.id === modelId)
    : models?.find((item) => item.is_default) ?? models?.[0];
}

export function ReasoningEffortOptions({ model }: { model?: ReplyCapabilities }) {
  const { t, i18n } = useTranslation("models");
  const zh = i18n.language?.startsWith("zh");
  return <>{model?.reasoning_levels?.map((level) => {
    const name = t(effortKey(level));
    return <option key={level} value={level}>
      {model.reasoning_switch_only && level !== "off" ? t("effortOn") : zh ? `${name}（${level}）` : `${name} (${level})`}
    </option>;
  })}</>;
}

export function ReasoningEffortSelect({ model, label, value, onChange, placeholder, disabled }: {
  model?: ReplyCapabilities; label: string; value?: string | null; placeholder?: string; disabled?: boolean;
  onChange: (effort: ReasoningEffort | "") => void;
}) {
  const { t } = useTranslation("models");
  const levels = model?.reasoning_levels ?? [];
  return <Select className="w-full" aria-label={label} disabled={disabled || !levels.length}
    value={levels.find((level) => level === value) ?? ""}
    onChange={(event) => onChange(levels.find((level) => level === event.target.value) ?? "")}>
    <option value="">{placeholder ?? t("effortProviderDefault")}</option>
    <ReasoningEffortOptions model={model} />
  </Select>;
}
