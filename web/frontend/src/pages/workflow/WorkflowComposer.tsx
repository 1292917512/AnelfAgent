import { useMemo, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { CheckCheck, Play, Save } from "lucide-react";
import { workflowApi, type WorkflowDefinition, type WorkflowRun, type WorkflowRunDetail, type WorkflowSpec } from "@/lib/api";
import { Modal, ConfirmDialog } from "@/components/ui/Modal";
import { Button, Input, Textarea } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { useDiscardChanges } from "@/hooks/useDiscardChanges";
import { useDialogSession } from "@/hooks/useDialogSession";

import { WorkflowFields } from "./WorkflowFields";
import { prepareWorkflow, readWorkflowFields } from "./spec-fields";

const EMPTY_SPEC: WorkflowSpec = { name: "", steps: [] };

type ComposerProps = { onClose: () => void } & (
  { mode?: "run"; source: WorkflowRunDetail | null; onStarted: (run: WorkflowRun) => void }
  | { mode: "definition"; definition: WorkflowDefinition | null; source?: WorkflowRunDetail; onSaved: (definition: WorkflowDefinition) => void }
);

export function WorkflowComposer(props: ComposerProps) {
  const { t } = useTranslation("workflow");
  const { source, onClose } = props;
  const saving = props.mode === "definition";
  const spec = saving ? props.definition?.spec ?? source?.spec : source?.spec;
  const initial = spec ?? EMPTY_SPEC;
  const [draft, setDraft] = useState<WorkflowSpec | string>(initial);
  const [modeError, setModeError] = useState(false);
  const prepared = useMemo(() => typeof draft === "string" ? null : prepareWorkflow(draft), [draft]);
  const ready = typeof draft === "string" ? !!draft.trim() : !!prepared?.name.trim() && prepared.steps.length > 0;
  const submitted = () => typeof draft === "string" ? JSON.parse(draft) : prepared;
  const [resumeOf, setResumeOf] = useState(source?.run.run_id ?? "");
  const [validated, setValidated] = useState<{ draft: WorkflowSpec | string; layers: string[][] } | null>(null);
  const [completion, setCompletion] = useState<(() => void) | null>(null);
  const session = useDialogSession(() => { if (completion) completion(); else onClose(); });
  const start = useMutation({
    mutationFn: () => workflowApi.startRun(submitted(), resumeOf.trim()).then((r) => r.data),
    onSuccess: (run) => {
      if (props.mode !== "definition") setCompletion(() => () => props.onStarted(run));
      session.close();
    },
  });
  const save = useMutation({
    mutationFn: () => workflowApi.saveDefinition(submitted(), props.mode === "definition" ? props.definition?.workflow_id : "").then((r) => r.data),
    onSuccess: (definition) => {
      if (props.mode === "definition") setCompletion(() => () => props.onSaved(definition));
      session.close();
    },
  });
  const validate = useMutation({
    mutationFn: async () => ({ draft, ...(await workflowApi.validate(submitted())).data }),
    onSuccess: (result) => setValidated({ draft: result.draft, layers: result.layers }),
  });
  const busy = start.isPending || save.isPending || validate.isPending;
  const changed = typeof draft === "string" ? draft !== JSON.stringify(initial, null, 2) : draft !== initial;
  const guard = useDiscardChanges(session.surfaceProps.open && (changed || resumeOf !== (source?.run.run_id ?? "")), session.close, busy);
  const example = () => change({
    name: t("start.exampleName"), steps: [
      { key: "research", kind: "ask", goal: t("start.exampleResearch") },
      { key: "summary", kind: "ask", depends_on: ["research"], goal: t("start.exampleSummary") },
    ],
  });
  const change = (value: WorkflowSpec | string) => { setDraft(value); setModeError(false); validate.reset(); start.reset(); save.reset(); };
  const switchMode = () => {
    if (typeof draft !== "string") {
      if (prepared) change(JSON.stringify(prepared, null, 2));
      return;
    }
    const parsed = readWorkflowFields(draft);
    if (!parsed) { setModeError(true); return; }
    change(draft === JSON.stringify(initial, null, 2) ? initial : parsed);
  };
  return <>
    <Modal {...session.surfaceProps} onClose={guard.requestClose} title={saving ? t(props.definition ? "definitions.edit" : "definitions.create") : source ? t("action.revise") : t("start.title")} width="max-w-3xl" dismissible={!busy}
      footer={<>
        <Button onClick={guard.requestClose} disabled={busy}>{t("common:cancel")}</Button>
        <Button onClick={() => validate.mutate()} disabled={!ready || busy} loading={validate.isPending}><CheckCheck size={15} />{t("start.validate")}</Button>
        <Button variant="primary" onClick={() => saving ? save.mutate() : start.mutate()} disabled={!ready || busy} loading={start.isPending || save.isPending}>
          {saving ? <Save size={15} /> : <Play size={15} />}{saving ? t("common:save") : t("start.submit")}
        </Button>
      </>}>
      <div className="space-y-4">
        <p className="text-sm text-muted">{t(saving ? "definitions.help" : "start.help")}</p>
        <div className="flex flex-wrap justify-between gap-2"><Button size="sm" onClick={switchMode} disabled={busy || (typeof draft !== "string" && !prepared)}>
          {t(typeof draft === "string" ? "builder.editFields" : "builder.editJson")}</Button>
          {draft === EMPTY_SPEC && <Button size="sm" onClick={example} disabled={busy}>{t("start.example")}</Button>}</div>
        {modeError && <p role="alert" className="text-sm text-danger">{t("builder.invalid")}</p>}
        {typeof draft === "string" ? <label className="block space-y-2 text-sm"><span>{t("start.spec")}</span>
          <Textarea rows={15} value={draft} onChange={e => change(e.target.value)} disabled={busy} spellCheck={false} className="font-mono text-xs leading-6" /></label>
          : <fieldset disabled={busy}><WorkflowFields spec={draft} onChange={change} /></fieldset>}
        {!saving && <label className="block space-y-2 text-sm"><span>{t("start.resumeOf")}</span>
          <Input value={resumeOf} onChange={(event) => setResumeOf(event.target.value)} disabled={busy} />
        </label>}
        {validated?.draft === draft && <div role="status" className="rounded-lg border border-ok/30 bg-ok/5 p-3">
          <p className="mb-2 text-sm text-ok">{t("start.valid")}</p>
          <div className="flex flex-wrap items-center gap-2 text-xs">{validated.layers.map((layer, index) =>
            <div key={index} className="rounded-md border border-border bg-card px-3 py-2">
              <span className="mr-2 text-muted">{t("start.layer", { count: index + 1 })}</span>{layer.join(" · ")}
            </div>)}</div>
        </div>}
        {(start.error || save.error || validate.error) && <QueryError compact error={start.error || save.error || validate.error} />}
      </div>
    </Modal>
    <ConfirmDialog {...guard.confirmProps} />
  </>;
}
