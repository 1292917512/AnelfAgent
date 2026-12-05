import { lazy, Suspense, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Pencil, Play, Plus, Trash2, Workflow } from "lucide-react";
import { workflowApi } from "@/lib/api";
import type { WorkflowDefinition, WorkflowRun } from "@/lib/types";
import { Button, EmptyState } from "@/components/ui";
import { ConfirmDialog } from "@/components/ui/Modal";
import { AsyncState, PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { ResourceCard, ResourceDetail, ResourceGrid } from "@/components/common/ResourceDirectory";
import { useDetailSelection } from "@/hooks/useDetailSelection";
const WorkflowComposer = lazy(() => import("./WorkflowComposer").then(m => ({ default: m.WorkflowComposer })));

export function DefinitionsPanel({ onStarted }: { onStarted: (run: WorkflowRun) => void }) {
  const { t, i18n } = useTranslation("workflow");
  const client = useQueryClient();
  const [page, setPage] = useState(0);
  const selection = useDetailSelection("definition");
  const { selected } = selection;
  const [editing, setEditing] = useState<{ definition: WorkflowDefinition | null } | null>(null);
  const [deleting, setDeleting] = useState(false);
  const query = useQuery({ queryKey: ["workflowDefinitions", page],
    enabled: !selected, queryFn: ({ signal }) => workflowApi.listDefinitions(30, page * 30, signal).then(r => r.data.definitions), staleTime: 15_000, throwOnError: false });
  const detail = useQuery({ queryKey: ["workflowDefinition", selected], enabled: !!selected,
    queryFn: ({ signal }) => { if (!selected) throw new Error("Missing definition"); return workflowApi.definitionDetail(selected, signal).then((r) => r.data); },
    staleTime: 15_000, throwOnError: false });
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["workflowDefinitions"] });
    void client.invalidateQueries({ queryKey: ["workflowDefinition"] });
  };
  const start = useMutation({ mutationFn: (id: string) => workflowApi.startDefinition(id).then((r) => r.data),
    onSuccess: (run) => { void client.invalidateQueries({ queryKey: ["workflowRuns"] }); onStarted(run); } });
  const remove = useMutation({ mutationFn: (id: string) => workflowApi.deleteDefinition(id), onSuccess: () => {
    setDeleting(false); selection.close(); client.removeQueries({ queryKey: ["workflowDefinition", selected] }); refresh();
  } });
  const definitions = query.data ?? [];
  const item = detail.data;
  return <div className="space-y-4">
    {selected ? <ResourceDetail key={selected} title={item?.name || selected} meta={item?.spec.description}
      backLabel={t("definitions.title")} onBack={selection.close} actions={item && <>
        <Button size="sm" variant="primary" loading={start.isPending} disabled={remove.isPending} onClick={() => start.mutate(selected)}><Play size={14} />{t("start.submit")}</Button>
        <Button size="sm" disabled={start.isPending || remove.isPending} onClick={() => setEditing({ definition: item })}><Pencil size={14} />{t("common:edit")}</Button>
        <Button size="icon" variant="ghost" title={t("common:delete")} disabled={start.isPending || remove.isPending} onClick={() => { remove.reset(); setDeleting(true); }}><Trash2 size={14} /></Button>
      </>}>
      <AsyncState pending={detail.isPending} error={detail.error} retry={() => void detail.refetch()}>
        {item && <>
          <ol className="grid gap-3 sm:grid-cols-2">{item.spec.steps.map(step => <li key={step.key} className="min-w-0 rounded-xl border border-border bg-card p-4">
            <h3 className="font-semibold text-heading wrap-anywhere">{step.key}</h3>
            <p className="mt-1 whitespace-pre-wrap text-sm wrap-anywhere">{step.kind === "tool" ? step.tool : step.goal}</p>
            {!!step.depends_on?.length && <p className="mt-2 text-xs text-muted">{t("builder.depends")} · {step.depends_on.join(", ")}</p>}
          </li>)}</ol>
          <details className="rounded-xl border border-border bg-card p-4"><summary className="cursor-pointer text-sm">{t("start.spec")} · JSON</summary>
            <pre className="mt-3 max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">{JSON.stringify(item.spec, null, 2)}</pre></details>
        </>}
      </AsyncState>
      {start.error && <QueryError compact error={start.error} />}
    </ResourceDetail> : <>
      <div className="flex flex-wrap items-center justify-between gap-3"><p className="text-sm text-muted">{t("definitions.help")}</p>
        <Button variant="primary" onClick={() => setEditing({ definition: null })}><Plus size={16} />{t("definitions.create")}</Button></div>
      <AsyncState pending={query.isPending} error={query.error} retry={() => void query.refetch()}>
        {!definitions.length && <EmptyState icon={Workflow} title={t("definitions.empty")} />}
        <ResourceGrid>{definitions.map(d => <ResourceCard key={d.workflow_id} id={d.workflow_id} icon={Workflow} title={d.name}
          meta={new Date(d.updated_at * 1000).toLocaleString(i18n.language)} onOpen={() => { start.reset(); remove.reset(); selection.open(d.workflow_id); }} />)}</ResourceGrid>
        {(page > 0 || definitions.length >= 30) && <nav className="flex items-center justify-center gap-3"><Button size="sm" disabled={!page || query.isFetching} onClick={() => setPage(page - 1)}>{t("list.previous")}</Button>
          <span className="text-xs text-muted">{t("list.page", {page: page + 1})}</span>
          <Button size="sm" disabled={definitions.length < 30 || query.isFetching} onClick={() => setPage(page + 1)}>{t("list.next")}</Button></nav>}
      </AsyncState>
    </>}
    {editing && <Suspense fallback={<PageSkeleton />}><WorkflowComposer mode="definition" definition={editing.definition} onClose={() => setEditing(null)} onSaved={definition => {
      setEditing(null); client.setQueryData(["workflowDefinition", definition.workflow_id], definition); setPage(0); refresh();
      if (selected !== definition.workflow_id) selection.open(definition.workflow_id);
    }} /></Suspense>}
    <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} onConfirm={() => { if (selected) remove.mutate(selected); }}
      title={t("definitions.deleteTitle")} danger loading={remove.isPending}
      message={<>{t("definitions.deleteMessage", { name: item?.name })}{remove.error && <QueryError compact error={remove.error} />}</>} />
  </div>;
}
