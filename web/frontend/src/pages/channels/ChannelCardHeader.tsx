import { ChevronRight, Radio } from "lucide-react";
import { useTranslation } from "react-i18next";
import { StatusDot } from "@/components/common/StatusDot";

export function ChannelCardHeader({ channelKey, name, status, statusLabel, count, open, onOpen }: {
  channelKey: string; name: string; status: string; statusLabel: string; count: number; open: boolean; onOpen: () => void;
}) {
  const { t } = useTranslation("channels");
  const tone = status === "running" ? "ok" : status === "error" ? "danger"
    : status === "starting" || status === "reconnecting" ? "warn" : "offline";
  const label = statusLabel.replace(/^[🟢🟡🔴⚪]\s*/u, "");
  const Name = open ? "h1" : "span";
  const Group = open ? "div" : "span";
  const content = <>
    <span className="resource-icon"><Radio size={20} /></span>
    <Group className="min-w-0 flex-1">
      <Group className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <Name className="text-base font-semibold text-heading wrap-anywhere">{name}</Name>
        <span className="inline-flex items-center gap-1.5 rounded-full bg-panel px-2 py-0.5 text-xs text-muted"><StatusDot status={tone} />{label}</span>
      </Group>
      <span className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-muted">
        <code className="wrap-anywhere">{channelKey}</code>{count > 0 && <span>{t("nConfigItems", { count })}</span>}
      </span>
    </Group>
  </>;
  return open ? <div className="resource-trigger">{content}</div>
    : <button type="button" data-resource-key={channelKey} className="resource-trigger" onClick={onOpen}>
      {content}<ChevronRight size={16} className="resource-chevron" />
    </button>;
}
