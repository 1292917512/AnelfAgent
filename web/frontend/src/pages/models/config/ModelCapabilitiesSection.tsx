import { useTranslation } from "react-i18next";
import type { ModelConfig } from "@/lib/types";
import { Select, Switch, Textarea } from "@/components/ui";
import { ReasoningDefaults } from "@/components/models/ReasoningDefaults";
import { MediaProtocolField, ModelTypeField } from "./ModelRoutingFields";
import type { ModelEditorState } from "./useModelEditor";

export function ModelCapabilitiesSection({ model, editor, managed }: { model: ModelConfig; editor: ModelEditorState; managed?: boolean }) {
  const { t } = useTranslation("models");
  const { draft, patch, thinking, editThinking, jsonErrors } = editor;
  return <section aria-label={t("editorCapabilities")} className="space-y-4 border-t border-border pt-5">
    <div>
      <h3 className="text-sm font-semibold text-heading">{t("editorCapabilities")}</h3>
      <p className="mt-1 text-xs text-muted">{t("editorCapabilitiesHint")}</p>
    </div>
    <div className="grid gap-3 sm:grid-cols-2">
      <div className="rounded-xl border border-border p-3">
        <div className="flex items-center justify-between gap-2 text-sm">
          <span>{t("vision")}</span>
          <Switch label={t("vision")} checked={draft.supports_vision ?? false} onChange={(supports_vision) => patch({ supports_vision })} />
        </div>
        {draft.supports_vision && <div className="mt-3 space-y-2 border-t border-border pt-3">
          <Select className="w-full" aria-label={t("visionFormat")} value={draft.vision_format || "base64"}
            onChange={(event) => patch({ vision_format: event.target.value })}>
            <option value="base64">base64</option><option value="url">URL</option><option value="both">base64 + URL</option>
          </Select>
          {!managed && <label className="flex items-center gap-2 text-xs leading-relaxed" title={t("videoUnderstandingHint")}>
            <input type="checkbox" className="accent-accent" checked={draft.supports_video ?? false} onChange={(event) => patch({ supports_video: event.target.checked })} />
            {t("videoUnderstanding")}
          </label>}
        </div>}
      </div>
      <div className="rounded-xl border border-border p-3">
        <div className="flex items-center justify-between gap-2 text-sm">
          <span>{t("toolCall")}</span>
          <Switch label={t("toolCall")} checked={draft.supports_tools ?? true} onChange={(supports_tools) => patch({ supports_tools })} />
        </div>
        {draft.supports_tools && <div className="mt-3 space-y-2 border-t border-border pt-3">
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" className="accent-accent" checked={draft.supports_forced_tool_choice ?? true}
              onChange={(event) => patch({ supports_forced_tool_choice: event.target.checked })} />
            {t("forcedToolChoice")}
          </label>
          <p className="text-xs leading-relaxed text-muted">{t("forcedToolChoiceHint")}</p>
        </div>}
      </div>
    </div>
    <div className="rounded-xl border border-border p-3 sm:p-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <span className="text-sm font-medium">{t("deepThinking")}</span>
        </div>
        <Switch label={t("deepThinking")} checked={draft.supports_reasoning ?? false} onChange={(supports_reasoning) => {
          patch({ supports_reasoning, ...(!supports_reasoning ? { reasoning_effort: "", reply_reasoning_auto: false } : {}) });
        }} />
      </div>
      {(draft.supports_reasoning || !!Object.keys(model.thinking ?? {}).length) && <div className="mt-4 space-y-3">
        {draft.supports_reasoning && <ReasoningDefaults model={model} value={draft} onChange={patch}
          saved={!editor.dirty && !editor.batchActive} generation={editor.generation} />}
        <details className="text-xs text-muted" open={jsonErrors.thinking ? true : undefined}>
          <summary className="cursor-pointer">{t("manualThinking")}</summary>
          <Textarea aria-label={t("modelFields.thinking")} aria-invalid={!!jsonErrors.thinking} rows={5}
            className="mt-2 font-mono text-xs" spellCheck={false} value={thinking}
            onChange={(event) => editThinking(event.target.value)} />
          <p className={jsonErrors.thinking ? "text-danger" : "text-muted"}>{jsonErrors.thinking ?? t("modelFields.thinkingHint")}</p>
        </details>
      </div>}
    </div>
    {!managed && <><ModelTypeField value={draft.model_types ?? []} onChange={(model_types) => patch({ model_types })} />
      <MediaProtocolField inherit value={draft.media_protocol_override ?? null}
        onChange={(media_protocol_override) => patch({ media_protocol_override })} /></>}
  </section>;
}
