import { Bot, Brain, FileText, MessagesSquare, PenLine, Wrench } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/Button";
import { useWorkbenchStore } from "@/stores/workbench-store";

function writeMessage() {
  useWorkbenchStore.getState().showSurface("chat");
  requestAnimationFrame(() => document.getElementById("web-chat-input")?.focus({ preventScroll: true }));
}

export function ActivityEmpty() {
  const { t } = useTranslation("workbench");
  return <div className="activity-empty">
    <div className="activity-network" aria-hidden="true">
      <svg viewBox="0 0 280 120" fill="none" stroke="currentColor" strokeWidth="1.5">
        <path d="M28 28H58C90 28 70 60 106 60H174C210 60 190 28 222 28H252" />
        <path d="M28 92H58C90 92 70 60 106 60H174C210 60 190 92 222 92H252" />
        <circle cx="80" cy="44" r="3" /><circle cx="200" cy="76" r="3" />
      </svg>
      <span><MessagesSquare /></span><span><Brain /></span>
      <span className="activity-network-agent"><Bot /></span>
      <span><FileText /></span><span><Wrench /></span>
    </div>
    <h3>{t("activity.empty")}</h3>
    <p>{t("activity.emptyHint")}</p>
    <Button variant="primary" onClick={writeMessage}><PenLine size={15} />{t("activity.writeMessage")}</Button>
  </div>;
}
