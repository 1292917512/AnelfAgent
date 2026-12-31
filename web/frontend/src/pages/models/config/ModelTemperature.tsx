import { useTranslation } from "react-i18next";
import { Input, Select } from "@/components/ui";
import { TemperatureControl } from "@/components/models/TemperatureControl";
import type { ModelConfig } from "@/lib/types";
import type { ModelEditorState } from "./useModelEditor";

export function ModelTemperature({ model, editor }: { model: ModelConfig; editor: ModelEditorState }) {
  const { t } = useTranslation("models");
  const { draft, patch, fieldErrors } = editor;
  const caps = model.temperature_capability;
  const mode = draft.temperature_mode ?? "auto";
  const status = caps?.configurable ? (mode === "auto" ? "unknown" : mode) : caps?.state ?? "unknown";
  const changed = draft.model?.trim() !== model.model || draft.chat_protocol !== (model.chat_protocol ?? "chat_completions");
  return <section aria-label={t("sampling.title")} className="space-y-3 border-t border-border pt-4">
    <div className="flex items-center justify-between gap-3">
      <h3 className="text-sm font-semibold text-heading">{t("sampling.title")}</h3>
      {caps?.configurable && !changed && <Select aria-label={t("sampling.support")} value={mode}
        onChange={event => {
          const value = event.target.value;
          if (value === "auto" || value === "disabled" || value === "adjustable")
            patch({ temperature_mode: value, ...(value !== "adjustable" ? { temperature: null } : {}) });
        }}>
        <option value="auto">{t("sampling.auto")}</option>
        <option value="adjustable">{t("sampling.allow")}</option>
        <option value="disabled">{t("sampling.disable")}</option>
      </Select>}
    </div>
    {changed ? <p className="text-xs text-muted">{t("sampling.changed")}</p> : <>
      {status !== "adjustable" && <p className="text-xs leading-relaxed text-muted">
        {t(`sampling.${status}`, { value: caps?.fixed })}
      </p>}
      {status === "adjustable" && <TemperatureControl label={t("sampling.model")} value={draft.temperature}
        capability={caps} reset={t("sampling.restore")} onChange={temperature => patch({ temperature })} />}
      {(status === "adjustable" || status === "unknown") && <div className="space-y-1.5">
        <Input type="number" step="any" min={0} max={2} aria-label="temperature"
          aria-invalid={!!fieldErrors.temperature} value={draft.temperature ?? ""} placeholder={t("modelFields.temperatureHint")}
          onChange={event => patch({ temperature: event.target.value === "" ? null : event.target.valueAsNumber })} />
        {fieldErrors.temperature && <p role="alert" className="text-xs text-danger">{t(fieldErrors.temperature)}</p>}
      </div>}
      {status !== "adjustable" && status !== "unknown" && draft.temperature != null &&
        <button type="button" className="text-xs text-accent" onClick={() => patch({ temperature: null })}>
          {t("sampling.restore")}
        </button>}
    </>}
  </section>;
}
