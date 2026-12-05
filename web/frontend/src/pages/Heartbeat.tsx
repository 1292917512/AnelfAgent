import { lazy, Suspense } from "react";
import { PageSkeleton } from "@/components/common/AsyncState";
import { useRouteTab } from "@/hooks/useRouteTab";
import { useTranslation } from "react-i18next";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { Activity, Settings2 } from "lucide-react";
const StatusPanel = lazy(() => import("./heartbeat/StatusPanel").then(m => ({ default: m.StatusPanel })));
const ConfigPanel = lazy(() => import("./heartbeat/ConfigPanel").then(m => ({ default: m.ConfigPanel })));

type HeartbeatTab = "status" | "config";

export default function Heartbeat() {
  const { t } = useTranslation("heartbeat");
  const [tab, setTab] = useRouteTab<HeartbeatTab>(["status", "config"], "status");

  const TABS: TabItem<HeartbeatTab>[] = [
    { key: "status", label: t("tabs.status"), icon: Activity },
    { key: "config", label: t("tabs.config"), icon: Settings2 },
  ];

  return (
    <PageContainer>
      <PageIntro />
      <TabBar tabs={TABS} activeTab={tab} onChange={setTab} />
      <Suspense key={tab} fallback={<PageSkeleton />}>{tab === "status" ? <StatusPanel /> : <ConfigPanel />}</Suspense>
    </PageContainer>
  );
}
