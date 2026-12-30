import { AlertCircle, CheckCircle2, Loader2, PauseCircle } from "lucide-react";
import { useTranslation } from "react-i18next";
import { hasActiveWork } from "@/lib/chat-activity";
import { isToolIssue } from "@/lib/activity-data";
import type { ActivityRun } from "@/lib/types/activity";
import { ExecutionLimitNotice } from "@/components/activity/ExecutionLimitNotice";

/** 仅从执行事实区分运行、后台未收束和终态；工具异常不改写轮次结果。 */
export function ActivityRunStatus({ run, runs = [run] }: { run: ActivityRun; runs?: readonly ActivityRun[] }) {
  const { t } = useTranslation("workbench");
  const active = runs.some(hasActiveWork);
  const pending = run.status !== "running" && active;
  const tone = active ? "active" : run.status === "completed" ? "complete" : ["failed", "error"].includes(run.status) ? "error" : "stopped";
  const Icon = active ? Loader2 : tone === "complete" ? CheckCircle2 : tone === "error" ? AlertCircle : PauseCircle;
  return <span className="activity-run-status" data-tone={tone}>
    <Icon size={13} className={active ? "animate-spin" : undefined} aria-hidden="true" />
    {t(pending ? "activity.backgroundWorking" : `activity.status.${run.status}`, { defaultValue: run.status })}
  </span>;
}

/** 旧记录的暂缓保存在 outcome，同样不计为已调用或出错。 */
export function useToolSummary(run: ActivityRun) {
  const { t } = useTranslation("workbench");
  let count = 0, deferred = 0, issues = false;
  for (const entry of run.entries) {
    if (entry.kind !== "tool") continue;
    if (entry.outcome === "deferred" || entry.status === "deferred") deferred++;
    else count++;
    issues ||= isToolIssue(entry);
  }
  const label = t("activity.operationCount", { count }) + (deferred ? ` · ${t("activity.deferredCount", { count: deferred })}` : "");
  return { label, issues };
}

/** 明确标记单次执行的结束边界，保留异常与后台工作的真实状态。 */
export function ActivityRunOutcome({ run }: { run: ActivityRun }) {
  const { t } = useTranslation("workbench");
  const active = hasActiveWork(run);
  const { label, issues } = useToolSummary(run);
  return <div className="activity-run-outcome" data-status={active ? "pending" : run.status} role="status">
    <div><ActivityRunStatus run={run} /><span className="activity-outcome-detail">{label}</span></div>
    <p>{t(active ? "activity.backgroundWorkingHint" : run.status === "completed" ? "activity.executionComplete" : "activity.executionEnded")}
      {issues && <span className="text-warn"> · {t("activity.needsAttention")}</span>}</p>
    {run.error && <p className="text-warn">{run.error}</p>}
    {run.status === "budget_exhausted" && run.limit && <ExecutionLimitNotice limit={run.limit} />}
  </div>;
}
