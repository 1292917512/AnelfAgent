import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { configApi, memoryApi } from "@/lib/api";
import type { MemoryFileInfo } from "@/lib/types";
import { QueryError } from "@/components/common/AsyncState";
import { Card } from "@/components/common/Card";
import { Calendar, formatDateKey } from "@/components/common/Calendar";
import { useSearchParams } from "react-router-dom";
import { NoteEditor } from "./NoteEditor";
import { ConfirmDialog } from "@/components/ui";
import { cn } from "@/lib/utils";
import { Trash2, FileText } from "lucide-react";

const EVENT_PATH_RE = /memory\/events\/(\d{4}-\d{2}-\d{2})\.md$/;

const eventPath = (date: string) => `memory/events/${date}.md`;

export function DailyNotesPanel() {
  const { t } = useTranslation("memory");
  const queryClient = useQueryClient();

  const { data: files = [] } = useQuery({
    queryKey: ["memoryFiles"],
    queryFn: () => memoryApi.files.list().then((r) => r.data),
  });
  const { data: mindConfig } = useQuery({
    queryKey: ["mindConfig"],
    queryFn: () => configApi.getMind().then((r) => r.data?.config || r.data),
  });
  const retentionDays = Number(
    (mindConfig as Record<string, unknown> | undefined)?.notes_events_retention_days ?? 30,
  );

  /** 日期 → 便签文件 映射 */
  const eventsByDate = useMemo(() => {
    const map = new Map<string, MemoryFileInfo>();
    for (const f of files) {
      const m = EVENT_PATH_RE.exec(f.path);
      const date = m?.[1];
      if (date) map.set(date, f);
    }
    return map;
  }, [files]);
  const sortedDates = useMemo(
    () => [...eventsByDate.keys()].sort().reverse(),
    [eventsByDate],
  );

  const [params, setParams] = useSearchParams();
  const requested = params.get("date") ?? "";
  const selected = /^\d{4}-\d{2}-\d{2}$/.test(requested) ? requested : formatDateKey(new Date());
  const selectDate = (day: string) => setParams(current => {
    const next = new URLSearchParams(current);
    next.set("date", day);
    return next;
  });
  const [pendingDelete, setPendingDelete] = useState<MemoryFileInfo | null>(null);
  const deleteMutation = useMutation({
    mutationFn: memoryApi.files.delete,
    onSuccess: (_response, file) => {
      void queryClient.invalidateQueries({ queryKey: ["memoryFiles"] });
      void queryClient.invalidateQueries({ queryKey: ["note-content", file.path] });
      setPendingDelete(null);
    },
    onError: () => { setPendingDelete(null); void queryClient.invalidateQueries({ queryKey: ["memoryFiles"] }); },
  });

  return (
    <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
      <Card title={t("daily.calendarTitle")}>
        {deleteMutation.error && <QueryError compact error={deleteMutation.error} title={t("common:requestFailed")} />}
        <Calendar
          selected={selected}
          onSelect={selectDate}
          markedDates={new Set(eventsByDate.keys())}
        />
        <div className="mt-4 pt-3 border-t border-border space-y-1 max-h-64 overflow-y-auto">
          {sortedDates.length === 0 && (
            <p className="text-xs text-muted py-2 text-center">{t("daily.empty")}</p>
          )}
          {sortedDates.map((date) => {
            const f = eventsByDate.get(date)!;
            return (
              <div
                key={date}
                className={cn(
                  "group flex items-center gap-2 p-2 rounded-md text-sm transition-colors cursor-pointer",
                  selected === date ? "bg-accent-subtle text-accent" : "text-foreground hover:bg-hover",
                )}
                onClick={() => selectDate(date)}
              >
                <FileText size={14} className="shrink-0 text-muted" />
                <span className="font-mono">{date}</span>
                <span className="text-[11px] text-muted ml-auto">
                  {t("nLines", { count: Number(f.lines) })}
                </span>
                <button
                  type="button" title={t("common:delete")} disabled={!f.revision}
                  onClick={(e) => { e.stopPropagation(); setPendingDelete(f); }}
                  className="opacity-0 group-hover:opacity-100 p-1 rounded text-muted hover:text-danger transition-[color,background-color,border-color,box-shadow,opacity]"
                >
                  <Trash2 size={13} />
                </button>
              </div>
            );
          })}
        </div>
      </Card>

      <div className="md:col-span-2">
        <NoteEditor key={selected} path={eventPath(selected)} title={selected}
          placeholder={t("daily.placeholder")} hint={t("daily.retentionHint", { days: retentionDays })} />
      </div>

      <ConfirmDialog
        open={pendingDelete !== null}
        onClose={() => setPendingDelete(null)}
        onConfirm={() => pendingDelete && deleteMutation.mutate(pendingDelete)}
        title={t("daily.deleteTitle")}
        message={t("daily.deleteConfirm", { date: pendingDelete?.path.match(EVENT_PATH_RE)?.[1] ?? "" })}
        confirmText={t("common:delete")}
        cancelText={t("common:cancel")}
        danger
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
