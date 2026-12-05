import { lazy } from "react";
import { TabContent } from "@/components/common/TabContent";
import { useRouteTab } from "@/hooks/useRouteTab";
import { useTranslation } from "react-i18next";
import { Plug, Server, FileJson } from "lucide-react";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { PageContainer, PageHeader } from "@/components/common/PageContainer";
import { ServersPanel } from "@/pages/mcp/ServersPanel";

const JsonConfigPanel = lazy(() => import("@/pages/mcp/JsonConfigPanel").then(m => ({ default: m.JsonConfigPanel })));

type McpTab = "servers" | "json";

export default function Mcp() {
  const { t } = useTranslation(["mcp"]);
  const [tab, setTab] = useRouteTab<McpTab>(["servers", "json"], "servers");

  const TABS: TabItem<McpTab>[] = [
    { key: "servers", label: t("mcp:tabServers"), icon: Server },
    { key: "json", label: t("mcp:tabJson"), icon: FileJson },
  ];

  return (
    <PageContainer>
      <PageHeader
        icon={<Plug size={20} className="text-accent" />}
        title={t("mcp:title")}
        subtitle={t("mcp:subtitle")}
      />
      <TabBar tabs={TABS} activeTab={tab} onChange={setTab} />
      <TabContent active={tab}>
        {tab === "servers" && <ServersPanel />}
        {tab === "json" && <JsonConfigPanel />}
      </TabContent>
    </PageContainer>
  );
}
