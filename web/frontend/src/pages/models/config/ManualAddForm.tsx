import { useState } from "react";
import axios from "axios";
import { useTranslation } from "react-i18next";
import { Plus } from "lucide-react";
import type { CreateModelConfig } from "@/lib/types";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";
import { useDialogSession } from "@/hooks/useDialogSession";
import { Button, Input, Modal, ConfirmDialog } from "@/components/ui";
import { MediaProtocolField, ModelTypeField } from "./ModelRoutingFields";
import { EMPTY_MANUAL_MODEL, type ManualModelForm } from "./shared";

/** 手动添加模型表单 */
export function ManualAddForm({
  onSubmit,
  onCancel,
  isPending,
}: {
  onSubmit: (data: CreateModelConfig) => Promise<void>;
  onCancel: () => void;
  isPending: boolean;
}) {
  const { t } = useTranslation(["models", "common"]);
  const [form, setForm] = useState<ManualModelForm>(EMPTY_MANUAL_MODEL);
  const [error, setError] = useState("");

  const session = useDialogSession(onCancel);
  const guard = useDiscardChanges(JSON.stringify(form) !== JSON.stringify(EMPTY_MANUAL_MODEL), session.close, isPending);

  const handleSubmit = async () => {
    const modelId = form.id.trim();
    if (!modelId) return;
    setError("");
    try {
      await onSubmit({
        id: modelId,
        model: form.model.trim() || modelId,
        context_window: form.context_window,
        model_types: form.model_types,
        media_protocol_override: form.media_protocol_override,
        supports_tools: form.supports_tools,
        supports_vision: form.supports_vision,
        supports_video: form.supports_vision && form.supports_video,
        supports_forced_tool_choice: form.supports_forced_tool_choice,
        supports_reasoning: form.supports_reasoning,
      });
      session.close();
    } catch (err) {
      const detail = axios.isAxiosError(err) ? err.response?.data?.detail : null;
      setError(`${t("createFailed")}: ${typeof detail === "string" ? detail : String(err)}`);
    }
  };

  return (
    <>
    <Modal {...session.surfaceProps} onClose={guard.requestClose} title={t("manualAddTitle")} dismissible={!isPending}
      footer={<>
        <Button disabled={isPending} onClick={guard.requestClose}>{t("common:cancel")}</Button>
        <Button variant="primary" onClick={handleSubmit} disabled={!form.id.trim()} loading={isPending}>
          <Plus size={14} />{t("common:create")}
        </Button>
      </>}>
    <fieldset disabled={isPending} className="space-y-4">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div className="space-y-1">
          <label className="text-xs font-medium text-muted">{t("modelId")} *</label>
          <Input aria-label={t("modelId")} value={form.id} placeholder={t("modelIdHint")}
            onChange={(e) => setForm({ ...form, id: e.target.value })} />
        </div>
        <div className="space-y-1">
          <label className="text-xs font-medium text-muted">{t("modelName")}</label>
          <Input aria-label={t("modelName")} value={form.model} placeholder={t("modelNameHint")}
            onChange={(e) => setForm({ ...form, model: e.target.value })} />
        </div>
        <div className="space-y-1">
          <label className="text-xs font-medium text-muted">{t("contextWindowLabel")}</label>
          <Input aria-label={t("contextWindowLabel")} type="number" min={0} step={1} value={form.context_window}
            onChange={(e) => setForm({ ...form, context_window: Number(e.target.value) })} />
        </div>
      </div>
      <ModelTypeField value={form.model_types} onChange={(model_types) => setForm({ ...form, model_types })} />
      <MediaProtocolField inherit value={form.media_protocol_override}
        onChange={(media_protocol_override) => setForm({ ...form, media_protocol_override })} />
      <div className="flex flex-wrap gap-4">
        <label className="flex items-center gap-2 cursor-pointer">
          <input type="checkbox" checked={form.supports_tools}
            onChange={(e) => setForm({ ...form, supports_tools: e.target.checked })}
            className="accent-accent w-3.5 h-3.5" />
          <span className="text-xs text-foreground">{t("toolCall")}</span>
        </label>
        <label className="flex items-center gap-2 cursor-pointer">
          <input type="checkbox" checked={form.supports_vision}
            onChange={(e) => setForm({ ...form, supports_vision: e.target.checked })}
            className="accent-accent2 w-3.5 h-3.5" />
          <span className="text-xs text-foreground">{t("vision")}</span>
        </label>
        {form.supports_vision && (
          <label className="flex items-center gap-2 cursor-pointer" title={t("videoUnderstandingHint")}>
            <input type="checkbox" checked={form.supports_video}
              onChange={(e) => setForm({ ...form, supports_video: e.target.checked })}
              className="accent-accent2 w-3.5 h-3.5" />
            <span className="text-xs text-foreground">{t("videoUnderstanding")}</span>
          </label>
        )}
        <label className="flex items-center gap-2 cursor-pointer">
          <input type="checkbox" checked={form.supports_reasoning}
            onChange={(e) => setForm({ ...form, supports_reasoning: e.target.checked })}
            className="accent-[rgb(168,85,247)] w-3.5 h-3.5" />
          <span className="text-xs text-foreground">{t("deepThinking")}</span>
        </label>
        <label className="flex items-center gap-2 cursor-pointer" title={t("forcedToolChoiceHint")}>
          <input type="checkbox" checked={form.supports_forced_tool_choice}
            onChange={(e) => setForm({ ...form, supports_forced_tool_choice: e.target.checked })}
            className="accent-accent w-3.5 h-3.5" />
          <span className="text-xs text-foreground">{t("forcedToolChoice")}</span>
        </label>
      </div>
      {error && <p className="text-xs text-danger">{error}</p>}
    </fieldset>
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
    </>
  );
}
