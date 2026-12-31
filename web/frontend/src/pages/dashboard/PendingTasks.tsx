import { Inbox } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Card } from "@/components/common/Card";
import { QueryError } from "@/components/common/AsyncState";
import type { ThinkingSnapshot } from "@/lib/types";

export function PendingTasks({ snapshot, wait, loading, error, retry }: { snapshot: ThinkingSnapshot | null; wait: number; loading: boolean; error: Error | null; retry: () => void }) {
  const { t } = useTranslation("status");
  const messages = snapshot?.pending_messages ?? [];
  const tasks = snapshot?.general_tasks ?? [];
  const attention = snapshot?.attention ?? [];
  const selected = new Set(attention.flatMap((frame) => frame.selected));
  return <>
    {!!attention.length && <Card title={t("attention.focus")}>
      <div className="overview-pending">{[...attention].reverse().map((frame) =>
        <div key={frame.scope}>
          <span className="overview-pending-type" data-state={frame.state}>{t(`attention.${frame.state}`)}</span>
          <span className="min-w-0 truncate text-sm" title={frame.scope}>{frame.task_name
            ? t("attention.task", { name: frame.task_name }) : frame.scope}</span>
          {frame.elapsed_seconds > 0 && <span className="ml-auto shrink-0 text-xs text-muted tabular-nums">{t("attention.elapsed", { seconds: frame.elapsed_seconds })}</span>}
        </div>)}
      </div>
    </Card>}
    <Card title={t("pendingTasks")} actions={wait > 0
      ? <span className="text-xs text-muted tabular-nums">{t("oldestWait", { seconds: wait })}</span>
      : <Inbox size={16} className="text-muted" />}>
      <div className="overview-pending">
        {messages.map((item) => {
          const state = selected.has(item.scope) ? "selected" : item.state ?? "pending";
          return <div key={item.scope}>
            <span className="overview-pending-type" data-state={state}>{t(`attention.${state}`)}</span>
            <div className="min-w-0">
              <p className="line-clamp-2 text-sm break-words">{item.preview || item.scope}</p>
              <div className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-muted tabular-nums">
                <span>{item.adapter_key || t("message")}</span>
                {item.kind && item.kind !== "activity" && <span>{t(`attention.${item.kind}`, { count: item.direct_count })}</span>}
                {!!item.waiting_seconds && <span>{t("attention.waiting", { seconds: item.waiting_seconds })}</span>}
                {!!item.first_shown_seconds && <span>{t("attention.firstShown", { seconds: item.first_shown_seconds })}</span>}
                {item.preview && <span className="truncate" title={item.scope}>{item.scope}</span>}
              </div>
            </div>
          </div>;
        })}
        {error ? <QueryError compact error={error} retry={retry} /> : !messages.length &&
          <p className="text-sm text-muted">{loading ? t("common:loading") : snapshot?.pending_messages ? t("noPendingTasks") : t("common:unavailable")}</p>}
      </div>
    </Card>
    {(tasks.length > 0 || !!snapshot?.pending_analysis_count) && <Card title={t("attention.otherTasks")}>
      <div className="overview-pending">
        {tasks.map((item, index) => <div key={`${item.scope}-${index}`}>
          <span className="overview-pending-type">{item.type}</span>
          <div className="min-w-0"><p className="line-clamp-2 text-sm break-words">{item.preview}</p>
            <span className="block truncate text-xs text-muted" title={item.scope}>{item.scope}</span></div>
        </div>)}
        {!!snapshot?.pending_analysis_count && <p className="text-xs text-muted">{t("entitiesWaiting", { count: snapshot.pending_analysis_count })}</p>}
      </div>
    </Card>}
  </>;
}
