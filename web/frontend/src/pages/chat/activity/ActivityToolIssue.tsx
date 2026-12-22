import { useState } from "react";
import { useTranslation } from "react-i18next";
import { activityRecord, activityToolStatus } from "@/lib/activity-data";
import type { ActivityEntry, ActivityRun } from "@/lib/types/activity";
import { ActivitySourceLabel, TaggedText } from "./ActivityReferences";
import { ActivityToolResult } from "./ActivityToolResult";

export function ActivityToolIssue({ entry, owner }: {
  entry: Extract<ActivityEntry, { kind: "tool" }>; owner: ActivityRun;
}) {
  const { t } = useTranslation("workbench");
  const [open, setOpen] = useState(false);
  const receipt = activityRecord(entry.result);
  const detail = [receipt.error, receipt.hint, receipt.message, receipt.stderr]
    .find((value): value is string => typeof value === "string" && !!value.trim());
  return <li className="activity-summary-delegate">
    <div className="flex items-center gap-2">
      <strong className="min-w-0 truncate font-mono">{entry.name}</strong>
      <span className="shrink-0 text-xs text-warn">{t(`activity.status.${activityToolStatus(entry)}`)}</span>
      <time className="ml-auto text-xs tabular-nums text-muted">{new Date(entry.ts * 1000).toLocaleTimeString()}</time>
    </div>
    <ActivitySourceLabel source={owner.source} />
    {!open && detail && <p className="break-words"><TaggedText content={detail.slice(0, 240)} /></p>}
    {entry.result && <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-accent">{t("activity.result")}</summary>
      {open && <>
        {entry.truncated && <p className="activity-note">{t("activity.truncated")}</p>}
        <ActivityToolResult result={entry.result} toolName={entry.name} />
      </>}
    </details>}
  </li>;
}
