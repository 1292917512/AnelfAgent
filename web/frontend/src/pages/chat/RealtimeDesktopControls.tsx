import { useTranslation } from "react-i18next";
import { Mic, Monitor, Square } from "lucide-react";
import type { VoiceDesktopReceipt } from "@/lib/types";
import type { CallState } from "./RealtimeCallBar";

function label(receipt: VoiceDesktopReceipt) {
  switch (receipt.state) {
    case "paused": return "call.desktopPaused";
    case "stopping": return "call.desktopStopping";
    case "running": return "call.desktopRunning";
    case "verifying": return "call.desktopVerifying";
    case "settled":
      if (!receipt.inputReleased) return "call.desktopCheckInput";
      if (receipt.notStarted) return "call.desktopNotStarted";
      if (receipt.partial) return "call.desktopPartial";
      if (receipt.cancelled) return "call.desktopStopped";
      return receipt.confirmed ? "call.desktopConfirmed" : "call.desktopReview";
  }
}

export function RealtimeDesktopControls({ call }: { call: CallState }) {
  const { t } = useTranslation("chat");
  const { desktop, shortcuts, desktopTask } = call;
  return (
    <>
      {desktop && (
        <div className="flex items-center flex-wrap gap-2 text-xs">
          <span role="status" className="break-words">
            {t(label(desktop))}
            {desktop.total && desktop.completed != null ? ` · ${desktop.completed} / ${desktop.total}` : ""}
          </span>
          {desktop.state !== "settled" && (
            <button type="button" onClick={() => call.stopDesktop(desktop.operationId)}
              disabled={desktop.state === "stopping" || call.connecting}
              className="flex items-center gap-1 ml-auto px-2 py-1 rounded-md bg-danger-solid text-white disabled:opacity-60">
              <Square size={12} />{t("call.desktopStop")}
            </button>
          )}
        </div>
      )}
      {call.callMode === "ptt" && (
        <div className="flex flex-wrap gap-2 items-center text-xs">
          <button type="button" aria-pressed={shortcuts} disabled={call.connecting || call.pttPressed}
            onClick={() => call.setShortcuts(!shortcuts)}
            className={`flex items-center gap-1 px-2 py-1 rounded-md disabled:opacity-60 ${shortcuts ? "bg-accent text-white" : "bg-hover"}`}>
            <Monitor size={13} />{t("call.desktopShortcuts")}
          </button>
          <span className="text-muted flex-1 min-w-32 text-[11px]" role="status">
            {shortcuts && desktopTask ? t(`call.desktopTask.${desktopTask}`)
              : t(shortcuts ? "call.desktopExamples" : "call.desktopOptIn")}
          </span>
        </div>
      )}
      {call.callMode === "ptt" && (
        <button
          type="button"
          disabled={call.connecting}
          aria-pressed={call.pttPressed}
          onKeyDown={(e) => {
            if (e.key !== " " && e.key !== "Enter") return;
            e.preventDefault();
            if (!e.repeat) call.pressPtt();
          }}
          onKeyUp={(e) => {
            if (e.key === " " || e.key === "Enter") call.releasePtt();
          }}
          onBlur={call.releasePtt}
          onPointerDown={(e) => {
            if (!e.isPrimary || e.button !== 0) return;
            e.preventDefault();
            call.pressPtt();
          }}
          onPointerUp={call.releasePtt}
          onPointerLeave={call.releasePtt}
          onPointerCancel={call.releasePtt}
          onContextMenu={(e) => e.preventDefault()}
          className={`w-full flex items-center justify-center gap-2 py-2 rounded-md text-sm
                     font-medium transition-colors touch-none select-none ${
                       call.pttPressed
                         ? "bg-accent text-white"
                         : "bg-hover text-foreground hover:bg-accent/80 hover:text-white"}`}
        >
          <Mic size={15} />
          {call.pttPressed ? t("call.pttRelease") : t("call.pttHold")}
        </button>
      )}
    </>
  );
}
