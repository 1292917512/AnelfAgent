import { useDialogSession } from "@/hooks/useDialogSession";
import { useTranslation } from "react-i18next";
import { FlaskConical, Save } from "lucide-react";
import type { ModelConfig, ProviderConfig } from "@/lib/types";
import { Button, ConfirmDialog, Modal } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";
import { useModelEditor } from "./useModelEditor";
import { ModelEditorFields } from "./ModelEditorFields";
import { ModelTestResult } from "./ModelTestResult";

export function ModelEditorDialog({ provider, model, onClose }: { provider: ProviderConfig; model: ModelConfig; onClose: () => void }) {
  const session = useDialogSession(onClose);
  const { t } = useTranslation(["models", "common"]);
  const editor = useModelEditor(provider, model, session.close);
  const guard = useDiscardChanges(editor.dirty, session.close, editor.busy);
  return <>
    <Modal {...session.surfaceProps} onClose={guard.requestClose} dismissible={!editor.busy} width="max-w-3xl"
      title={<span className="min-w-0">{t("editModel")} <span className="mt-1 block break-all text-xs font-normal text-muted">{model.id}</span></span>}
      footer={<>
        <Button size="sm" disabled={editor.busy} onClick={guard.requestClose}>{t("common:cancel")}</Button>
        {editor.draft.model_types?.includes("chat") && <Button size="sm" disabled={editor.busy || editor.conflict || provider.provider_enabled === false || provider.account_enabled === false || !editor.draft.enabled}
          onClick={() => void editor.save(true)}><FlaskConical size={14} />{t("saveAndTest")}</Button>}
        <Button size="sm" variant="primary" disabled={editor.conflict} loading={editor.busy} onClick={() => void editor.save(false)}><Save size={14} />{t("common:save")}</Button>
      </>}>
      {editor.conflict && <p role="alert" className="mb-3 rounded-lg bg-warn/10 p-3 text-sm text-warn">{t("modelEditConflict")}</p>}
      <fieldset disabled={editor.busy || editor.conflict}><ModelEditorFields provider={provider} model={model} editor={editor} /></fieldset>
      {!editor.conflict && editor.error && <div className="mt-4"><QueryError compact error={editor.error} /></div>}
      <div className="mt-4"><ModelTestResult test={editor.test} stale={editor.stale} /></div>
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
  </>;
}
