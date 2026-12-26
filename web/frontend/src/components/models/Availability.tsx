import { useTranslation } from "react-i18next";
import type { ModelAvailability } from "@/lib/types/models";

export { canSelect } from "@/lib/model-availability";

/** 不将临时额度暂停渲染成用户手动停用。 */
export function Availability({ item }: { item: ModelAvailability }) {
  const { t } = useTranslation("models");
  const state = item.availability;
  if (!state || state === "ready" || state === "disabled") return null;
  const title = state === "paused" && item.paused_until
    ? t("account.cooldown", { time: new Date(item.paused_until * 1000).toLocaleString() })
    : t(`availability.${state}`);
  return <span title={title} className="inline-flex max-w-full rounded-md border border-warn/30 bg-warn/5 px-1.5 py-0.5 text-[11px] text-warn">
    {t(`availability.${state}`)}
  </span>;
}
