import { useDetailSelection } from "@/hooks/useDetailSelection";
import { useRouteTab } from "@/hooks/useRouteTab";
import { lazy, Suspense, useState } from "react";
import { useTranslation } from "react-i18next";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { FlaskConical } from "lucide-react";
import { ChannelsPanel } from "@/pages/channels/ChannelsPanel";
import { TabContent } from "@/components/common/TabContent";
import type { ChannelToolsTarget } from "@/pages/channels/ChannelToolsDrawer";

const ChannelTestPanel = lazy(() => import("./channels/ChannelTestPanel").then(m => ({ default: m.ChannelTestPanel })));
const ChannelToolsDrawer = lazy(() => import("./channels/ChannelToolsDrawer").then(m => ({ default: m.ChannelToolsDrawer })));

type ChannelTab = "channels" | "test";

export default function Channels() {
  const { t } = useTranslation("channels");
  const [activeTab, setActiveTab] = useRouteTab<ChannelTab>(["channels", "test"], "channels");
  const detail = useDetailSelection("channel");
  const [search, setSearch] = useState("");
  const [toolsChannel, setToolsChannel] = useState<ChannelToolsTarget | null>(null);
  const [testChannelKey, setTestChannelKey] = useState<string>("");

  const tabs: TabItem<ChannelTab>[] = [
    { key: "channels", label: t("tabs.channels") },
    { key: "test", label: t("tabs.test"), icon: FlaskConical },
  ];

  return (
    <PageContainer>
      {(activeTab === "test" || !detail.selected) && <PageIntro />}
      <TabBar tabs={tabs} activeTab={activeTab} onChange={setActiveTab} />

      <TabContent active={activeTab}>
        {activeTab === "test" ? (
          <ChannelTestPanel initialKey={testChannelKey} />
        ) : (
          <ChannelsPanel key={detail.selected ?? ""} expanded={detail.selected} onOpen={detail.open} onBack={detail.close}
            search={search} onSearch={setSearch} onOpenTools={setToolsChannel} />
        )}
      </TabContent>
      {toolsChannel && (
        <Suspense fallback={null}>
          <ChannelToolsDrawer
            channel={toolsChannel}
            onClose={() => setToolsChannel(null)}
            onGoTest={(key) => {
              setToolsChannel(null);
              setTestChannelKey(key);
              setActiveTab("test");
            }}
          />
        </Suspense>
      )}
    </PageContainer>
  );
}
