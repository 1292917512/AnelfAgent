import { lazy, Suspense, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Play, Trash2, Pencil, Plus, ListChecks } from "lucide-react";
import { tasksApi } from "@/lib/api";
import type { TaskConfig } from "@/lib/types";
import { ResourceCard, PagedResourceGrid, ResourceDetail } from "@/components/common/ResourceDirectory";
import { useDetailSelection } from "@/hooks/useDetailSelection";
import { Button, ConfirmDialog, EmptyState, Select } from "@/components/ui";
import { ListToolbar } from "@/components/common/ListToolbar";
import { AsyncState, PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { taskIdentity } from "./task-identity";
import { LastRunLine, TaskHistoryList } from "./TaskHistory";

const TaskDetail = lazy(() => import("./TaskForm").then(m => ({ default: m.TaskDetail })));
const TaskEditor = lazy(() => import("./TaskEditor").then(m => ({ default: m.TaskEditor })));

export function TasksPanel() {
  const { t } = useTranslation(["appconfig", "common"]);
  const client = useQueryClient();
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState("all");
  const [editor, setEditor] = useState<{ task: TaskConfig | null } | null>(null);
  const detail = useDetailSelection("task");
  const [deleting, setDeleting] = useState<TaskConfig | null>(null);
  const tasks = useQuery({ queryKey: ["tasks"], queryFn: () => tasksApi.list().then((r) => r.data), refetchInterval: 15000, throwOnError: false });
  const remove = useMutation({
    mutationFn: (task: TaskConfig) => tasksApi.delete(task.name, task.folder ?? ""),
    onSuccess: () => { void client.invalidateQueries({ queryKey: ["tasks"] }); setDeleting(null); if (detail.selected) detail.close(); },
  });
  const trigger = useMutation({
    mutationFn: (task: TaskConfig) => tasksApi.trigger(task.name, task.folder ?? ""),
    onSuccess: () => { void client.invalidateQueries({ queryKey: ["tasks"] }); void client.invalidateQueries({ queryKey: ["task-history"] }); },
  });
  const needle = search.trim().toLowerCase();
  const matches = (tasks.data ?? []).filter(task => [task.name, task.display_name, task.description, task.folder].join(" ").toLowerCase().includes(needle)
    && (status === "all" || task.enabled === (status === "enabled")));
  const selected = tasks.data?.find(task => taskIdentity(task) === detail.selected);
  const actions = (task: TaskConfig) => <>
    <Button size="sm" loading={trigger.isPending && taskIdentity(trigger.variables) === taskIdentity(task)}
      disabled={!task.enabled || trigger.isPending} onClick={() => trigger.mutate(task)}><Play size={13} />{t("tasks.execute")}</Button>
    <Button size="icon" variant="ghost" title={t("common:edit")} onClick={() => setEditor({ task })}><Pencil size={14} /></Button>
    <Button size="icon" variant="ghost" title={t("common:delete")} onClick={() => { remove.reset(); setDeleting(task); }}><Trash2 size={14} /></Button>
  </>;
  return <div className="space-y-4">
    {!detail.selected && <ListToolbar search={search} onSearch={value => { setSearch(value); setPage(1); }} count={tasks.data ? matches.length : undefined}>
      <Select aria-label={t("common:status")} value={status} onChange={event => { setStatus(event.target.value); setPage(1); }}>
        <option value="all">{t("common:all")}</option><option value="enabled">{t("tasks.enableTask")}</option><option value="disabled">{t("tasks.disabled")}</option>
      </Select>
      <Button variant="primary" onClick={() => setEditor({ task: null })}><Plus size={15} />{t("tasks.addTask")}</Button>
    </ListToolbar>}
    {tasks.data && tasks.error && <QueryError compact title={t("common:refreshFailedCached")} error={tasks.error} retry={() => void tasks.refetch()} />}
    {trigger.error && <QueryError compact error={trigger.error} />}
    <AsyncState pending={tasks.isPending} error={!tasks.data ? tasks.error : undefined} retry={() => void tasks.refetch()}>
      {detail.selected ? <ResourceDetail key={detail.selected} onBack={detail.close} backLabel={t("nav:tasks")}
        title={selected?.display_name || selected?.name || t("common:noMatches")} meta={selected?.description} actions={selected && actions(selected)}>
        {selected && <div className="space-y-4 rounded-xl border border-border bg-card p-4 md:p-6">
          {selected.last_run && <LastRunLine lastRun={selected.last_run} t={t} />}
          <TaskDetail task={selected} /><TaskHistoryList name={selected.name} t={t} />
        </div>}
      </ResourceDetail> : <>
        {!matches.length && <EmptyState icon={ListChecks} title={t(needle || status !== "all" ? "common:noMatches" : "tasks.empty")} />}
        <PagedResourceGrid items={matches} page={page} onPage={setPage}>{task => <ResourceCard key={taskIdentity(task)} id={taskIdentity(task)} icon={ListChecks}
          title={task.display_name || task.name} description={task.description} onOpen={() => detail.open(taskIdentity(task))}
          meta={<><span>{[task.folder, task.name].filter(Boolean).join("/")}{!task.enabled && " · " + t("tasks.disabled")}</span>
            {task.last_run && <LastRunLine lastRun={task.last_run} t={t} />}</>} actions={actions(task)} />}</PagedResourceGrid>
      </>}
    </AsyncState>
    {editor && <Suspense fallback={<PageSkeleton />}><TaskEditor task={editor.task} onClose={saved => {
      setEditor(null);
      if (saved?.name && detail.selected && taskIdentity(saved) !== detail.selected) detail.open(taskIdentity(saved));
    }} /></Suspense>}
    <ConfirmDialog open={!!deleting} title={t("common:delete")} message={<>{t("tasks.confirmDelete", { name: deleting?.display_name || deleting?.name || "" })}{remove.error && <QueryError compact error={remove.error} />}</>}
      onClose={() => setDeleting(null)} onConfirm={() => { if (deleting) remove.mutate(deleting); }} danger loading={remove.isPending} />
  </div>;
}
