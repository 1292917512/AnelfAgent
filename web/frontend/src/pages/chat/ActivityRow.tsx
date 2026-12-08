import { useTranslation } from "react-i18next";
import { Loader2 } from "lucide-react";
import { useChatStore } from "@/stores/chat-store";
import { useNow } from "@/hooks/useNow";
import { useWorkbenchStore } from "@/stores/workbench-store";
import { useChatActivity } from "./useChatActivity";

/** 当前 Web 消息的等待状态，不混入其他会话的工具活动。 */
export function ActivityRow() {
  const { t } = useTranslation("workbench");
  const submittedSince = useChatStore((state) => state.buckets[state.activeChatId]?.sendingSince);
  const submitting = useChatStore((state) => state.buckets[state.activeChatId]?.submitting);
  const { run, background, busy } = useChatActivity();
  const since = submittedSince ?? (run ? run.started_at * 1000 : null);
  const now = useNow(!!since);
  if (!busy) return null;
  function activityLabel() {
    if (submitting) return t("execution.submitting");
    if (!run) return background ? t("execution.executing", { name: t("activity.kinds.delegation") }) : t("execution.accepted");

    let generated = false;
    for (let i = run.entries.length - 1; i >= 0; i--) {
      const entry = run.entries[i];
      if (entry?.kind === "model") generated = true;
      if (!entry || !("status" in entry) || entry.status !== "running") continue;
      if (entry.kind === "hook" && entry.mode === "sync" && entry.phase === "judgment") return t("activity.jevJudging");
      if (entry.kind === "phase") return t(`activity.phases.${entry.name}`);
      if (entry.kind === "model") return t("execution.generating");
      if (entry.kind === "tool") return t("execution.executing", { name: entry.name });
      if (entry.kind === "context") return t("activity.contextPreparing");
    }
    return t(generated ? "activity.finishing" : "activity.contextPreparing");
  }

  return <button className="flex items-center gap-2 py-2 text-xs text-muted" onClick={() => useWorkbenchStore.getState().showExecution()}>
    <Loader2 size={14} className="animate-spin text-accent" />{activityLabel()}
    {since && <span className="tabular-nums">{Math.max(0, Math.floor((now - since) / 1000))}s</span>}
  </button>;
}
