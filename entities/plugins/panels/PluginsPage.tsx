import { lazy } from "react";
import { TabContent } from "@/components/common/TabContent";
import { useTranslation } from "react-i18next";
import { Activity, Download, Package, Settings2 } from "lucide-react";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { TabBar } from "@/components/common/TabBar";
import { useRouteTab } from "@/hooks/useRouteTab";
import { InstalledSection } from "./InstalledSection";

const BrowseSection = lazy(() => import("./BrowseSection").then(m => ({ default: m.BrowseSection })));
const MarketplaceSection = lazy(() => import("./MarketplaceSection").then(m => ({ default: m.MarketplaceSection })));
const OperationsSection = lazy(() => import("./OperationsSection").then(m => ({ default: m.OperationsSection })));

const TABS = ["installed", "browse", "marketplaces", "operations"] as const;

export default function PluginsPage() {
  const { t } = useTranslation("plugins");
  const [tab, setTab] = useRouteTab(TABS, "installed");
  return (
    <PageContainer>
      <PageIntro />
      <TabBar activeTab={tab} onChange={setTab} tabs={[
        { key: "installed", label: t("installed"), icon: Package },
        { key: "browse", label: t("browse"), icon: Download },
        { key: "operations", label: t("operations"), icon: Activity },
        { key: "marketplaces", label: t("sourceSettings"), icon: Settings2 },
      ]} />
      <TabContent active={tab}>
        {tab === "installed" && <InstalledSection onBrowse={() => setTab("browse")} />}
        {tab === "browse" && <BrowseSection onViewMarkets={() => setTab("marketplaces")} />}
        {tab === "operations" && <OperationsSection />}
        {tab === "marketplaces" && <MarketplaceSection />}
      </TabContent>
    </PageContainer>
  );
}
