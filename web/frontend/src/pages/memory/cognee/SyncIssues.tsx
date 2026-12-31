import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { MemorySourceLink } from "@/components/common/MemorySourceLink";
import { Badge, Button, ConfirmDialog } from "@/components/ui";
import { memoryApi } from "@/lib/api";
import { isApiConflict } from "@/lib/api/client";
import { memoryRecordId, memoryReferenceHref } from "@/lib/memory-navigation";
import type { CogneeIssueAction, CogneeSyncIssue } from "@/lib/types";

const statusVariant = { failed: "danger", processing: "accent", pending: "warn" } as const;

function IssueSource({ item }: { item: CogneeSyncIssue }) {
  const { t } = useTranslation("memory");
  const source = t(`cognee.issues.${item.entry_kind}`, { id: memoryRecordId(item.reference) ?? item.entry_id });
  return <MemorySourceLink to={item.reference ? memoryReferenceHref(item.reference) : undefined}
    label={t("cognee.issues.openSource", { source })}>
    {source}
  </MemorySourceLink>;
}

export function SyncIssues({ count, disabled }: { count: number; disabled: boolean }) {
  const { t } = useTranslation("memory");
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [after, setAfter] = useState(0);
  const [target, setTarget] = useState<CogneeSyncIssue | null>(null);
  const issues = useQuery({
    queryKey: ["cogneeIssues", after, count],
    queryFn: async () => (await memoryApi.cognee.issues(after)).data,
    enabled: open,
    retry: false,
    throwOnError: false,
    refetchInterval: query => query.state.data?.items.some(item => item.status !== "failed") ? 5000 : false,
  });
  const resolve = useMutation({
    mutationFn: async ({ item, action }: { item: CogneeSyncIssue; action: CogneeIssueAction }) =>
      (await memoryApi.cognee.resolveIssue(item, action)).data,
    onSuccess: () => {
      setTarget(null);
      if (issues.data?.items.length === 1) setAfter(0);
    },
    onSettled: async () => {
      await Promise.all(["cogneeIssues", "cogneeStatus", "memoryHealth"].map(key =>
        client.invalidateQueries({ queryKey: [key] })));
    },
  });
  if (!count && !open) return null;
  const blocked = disabled || issues.isError || issues.isFetching || resolve.isPending;
  const current = target && issues.data?.items.find(item =>
    item.queue_id === target.queue_id && item.revision === target.revision && item.actions.includes("skip"));
  const changed = !current || disabled || issues.isError || isApiConflict(resolve.error);
  const next = issues.data?.next_after;
  return <div className="min-w-0 rounded-xl border border-border">
    <div className="flex items-center gap-2 px-3">
      <button type="button" className="flex min-w-0 flex-1 items-center gap-2 py-3 text-left font-medium text-heading"
        aria-expanded={open} disabled={resolve.isPending} onClick={() => { setOpen(!open); setAfter(0); resolve.reset(); }}>
        {open ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
        {t("cognee.issues.title", { count })}
      </button>
      {open && <Button variant="ghost" size="sm" aria-label={t("common:refresh")}
        disabled={issues.isFetching || resolve.isPending} onClick={() => void issues.refetch()}>
        <RefreshCw size={14} className={issues.isFetching ? "animate-spin" : ""} />
      </Button>}
    </div>
    {open && <div className="border-t border-border px-3 pb-2 text-xs">
      {issues.isPending && <p role="status" className="py-3">{t("common:loading")}</p>}
      {issues.error && <QueryError error={issues.error} retry={() => void issues.refetch()} compact />}
      {resolve.error && !target && <QueryError error={resolve.error} title={t("common:requestFailed")} compact />}
      {resolve.data && <p role="status" className="pt-3 text-accent">
        {t(`cognee.issues.${resolve.data.status}`, { id: resolve.data.queue_id })}
      </p>}
      {issues.data && !issues.data.items.length && <p className="py-3">{t("cognee.issues.empty")}</p>}
      <ul className="divide-y divide-border">
        {issues.data?.items.map(item => <li key={item.queue_id} className="flex flex-wrap items-center gap-2 py-3">
          <div className="min-w-0 flex-1 basis-56 space-y-1 break-words">
            <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm font-medium text-heading">
              <IssueSource item={item} />
              <span className="text-xs font-normal text-muted">{t("cognee.issues.attempts", {
                id: item.queue_id, attempts: item.attempts,
              })}</span>
            </p>
            <p className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <Badge variant={statusVariant[item.status]} className="text-xs">
                {t(`cognee.issues.${item.status}`)}
              </Badge>
              <span>{t(`cognee.issues.reason.${item.reason}`)}</span>
            </p>
            {!!item.fields?.length && <p className="break-words font-mono text-muted">
              {item.fields.join(", ")}
            </p>}
            {item.operation === "delete" && <p>{t("cognee.issues.withdraw")}</p>}
          </div>
          {item.actions.length > 0 && <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
            {item.actions.includes("retry") && <Button size="sm" disabled={blocked}
              onClick={() => resolve.mutate({ item, action: "retry" })}>{t("cognee.issues.retry")}</Button>}
            {item.actions.includes("skip") && <Button size="sm" variant="ghost" disabled={blocked}
              onClick={() => { resolve.reset(); setTarget(item); }}>{t("cognee.issues.skip")}</Button>}
          </div>}
        </li>)}
      </ul>
      <div className="flex justify-end gap-2">
        {after > 0 && <Button variant="ghost" size="sm" disabled={resolve.isPending}
          onClick={() => setAfter(0)}>{t("cognee.issues.first")}</Button>}
        {next != null && <Button size="sm" disabled={blocked} onClick={() => setAfter(next)}>
          {t("cognee.issues.next")}</Button>}
      </div>
    </div>}
    {target && <ConfirmDialog open title={t("cognee.issues.confirm", { id: target.queue_id })}
      message={<div className="space-y-3">
        <p><IssueSource item={target} /> · {t(`cognee.issues.reason.${target.reason}`)}</p>
        <p>{t("cognee.issues.consequence")}</p>
        {changed ? <p className="font-medium text-warn" role="alert">{t("cognee.issues.changed")}</p>
          : resolve.error && <QueryError error={resolve.error} title={t("common:requestFailed")} compact />}
      </div>}
      confirmText={t("cognee.issues.skip")} loading={resolve.isPending} confirmDisabled={changed || blocked}
      onClose={() => { setTarget(null); resolve.reset(); }}
      onConfirm={() => { if (current && !changed && !blocked) resolve.mutate({ item: current, action: "skip" }); }} />}
  </div>;
}
