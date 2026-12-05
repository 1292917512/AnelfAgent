import { ExecutionTimeline } from "@/components/thinking/ExecutionTimeline";
import { useTranslation } from "react-i18next";

export default function Thinking() {
  const { t } = useTranslation("thinking");
  return <><h1 className="sr-only">{t("title")}</h1><ExecutionTimeline /></>;
}
