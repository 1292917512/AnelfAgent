import { useTranslation } from "react-i18next";
import { RotateCcw, Trash2 } from "lucide-react";
import type { TaskSchedule } from "@/lib/types";
import { Button, Input, Select } from "@/components/ui";
import { ModelSelect } from "@/components/models/ModelSelect";
import { ReasoningEffortSelect, useEffortModel } from "@/components/common/ReasoningEffortSelect";
import { TimeChipList } from "./TimeChipList";
import { scheduleModeLabels } from "./schedule-modes";

export function ScheduleRow({ schedule, taskModel, interval, onUpdate, onRemove, onReset }: {
  schedule: TaskSchedule; taskModel?: string | null; interval: number; onUpdate: (patch: Partial<TaskSchedule>) => void; onRemove: () => void; onReset: () => void;
}) {
  const { t } = useTranslation("heartbeat");
  const model = useEffortModel(schedule.model_id || taskModel);
  const idle = schedule.mode === "idle";
  const frequency = schedule.every_n_beats ?? 10;
  const valid = Number.isInteger(frequency) && frequency > 0;
  const counter = schedule.beat_count ?? 0;
  return <div className="grid min-w-0 gap-4">
    <label className="grid gap-1 text-sm sm:max-w-xs">{t("schedule.triggerMode")}
      <Select value={schedule.mode} onChange={e => {
        const mode = e.target.value;
        if (mode === "heartbeat" || mode === "manual" || mode === "idle" || mode === "scheduled") {
          onUpdate(valid ? { mode } : { mode, every_n_beats: undefined });
        }
      }}>{Object.entries(scheduleModeLabels).map(([mode, key]) => <option key={mode} value={mode}>{t(key)}</option>)}</Select>
    </label>
    {(idle || schedule.mode === "heartbeat") && <div className="space-y-2 rounded-xl border border-border bg-elevated p-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span>{t(idle ? "schedule.idleAfter" : "schedule.every")}</span>
        <Input type="number" min={1} step={1} required aria-label={t(idle ? "schedule.idleBeats" : "schedule.beats")}
          className="!w-24" value={Number.isFinite(frequency) ? frequency : ""} aria-invalid={!valid}
          onChange={e => onUpdate({ every_n_beats: e.currentTarget.valueAsNumber })} />
        <span>{t(idle ? "schedule.idleBeats" : "schedule.beats")}</span>
        {valid && <span className="rounded-full bg-accent-subtle px-2 py-1 text-xs text-accent">≈ {Math.round(frequency * interval / 60)} {t("config.minutes")}</span>}
      </div>
      {(idle || counter > 0) && <div className="flex items-center gap-2 text-xs text-muted">
        <span>{t(idle ? "schedule.idleProgress" : "schedule.progress")} · {counter} / {valid ? frequency : "—"}</span>
        {!idle && <Button size="icon" variant="ghost" title={t("schedule.resetCounter")} onClick={onReset}><RotateCcw size={14} /></Button>}
      </div>}
      {idle && <p className="text-xs text-muted">{t("schedule.idleHint")}</p>}
    </div>}
    {schedule.mode === "scheduled" && <TimeChipList times={schedule.schedule_times ?? []} onChange={schedule_times => onUpdate({ schedule_times })} />}
    {schedule.mode === "manual" && <p className="text-sm text-muted">{t("schedule.manualOnly")}</p>}
    <div className="grid gap-3 sm:grid-cols-2">
      <div className="grid gap-1 text-sm"><span>{t("schedule.defaultModel")}</span>
        <ModelSelect label={t("schedule.defaultModel")} className="w-full" modelType="chat" allowEmpty value={schedule.model_id ?? ""}
          onChange={model_id => onUpdate({ model_id: model_id || undefined, reasoning_effort: undefined })} /></div>
      <label className="grid gap-1 text-sm">{t("schedule.effort")}
        <ReasoningEffortSelect label={t("schedule.effort")} model={model} value={schedule.reasoning_effort}
          placeholder={t("schedule.followModel")} onChange={(effort) => onUpdate({ reasoning_effort: effort || undefined })} />
      </label>
    </div>
    <div className="border-t border-border pt-2"><Button size="sm" variant="ghost" onClick={onRemove}>
      <Trash2 size={14} />{t("schedule.removeTask", { name: schedule.task_name })}</Button></div>
  </div>;
}
