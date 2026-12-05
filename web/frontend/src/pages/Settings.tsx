import { lazy } from "react";
import { TabContent } from "@/components/common/TabContent";
import { useRouteTab } from "@/hooks/useRouteTab";
import { useTranslation } from "react-i18next";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { SysConfigPanel } from "./settings/SysConfigPanel";

const SystemPanel = lazy(() => import("./settings/SystemPanel").then(m => ({ default: m.SystemPanel })));
const PythonPanel = lazy(() => import("./settings/PythonPanel").then(m => ({ default: m.PythonPanel })));
const GitPanel = lazy(() => import("./settings/GitPanel").then(m => ({ default: m.GitPanel })));
const ConfigStatusPanel = lazy(() => import("./settings/ConfigStatusPanel").then(m => ({ default: m.ConfigStatusPanel })));
const LocalModelsPanel = lazy(() => import("./settings/LocalModelsPanel").then(m => ({ default: m.LocalModelsPanel })));

type SettingsTab = "sysConfig" | "system" | "python" | "git" | "config" | "localModels";

export default function Settings() {
  const { t } = useTranslation("settings");
  const [tab, setTab] = useRouteTab<SettingsTab>(["sysConfig", "system", "python", "git", "config", "localModels"], "sysConfig");

  const TAB_KEYS: TabItem<SettingsTab>[] = [
    { key: "sysConfig", label: t("tabs.sysConfig") },
    { key: "system", label: t("tabs.system") },
    { key: "python", label: t("tabs.python") },
    { key: "git", label: t("tabs.git") },
    { key: "config", label: t("tabs.config") },
    { key: "localModels", label: t("tabs.localModels") },
  ];

  return (
    <PageContainer>
      <PageIntro />
      <TabBar tabs={TAB_KEYS} activeTab={tab} onChange={setTab} />

      <TabContent active={tab}>
        {tab === "sysConfig" && <SysConfigPanel />}
        {tab === "system" && <SystemPanel />}
        {tab === "python" && <PythonPanel />}
        {tab === "git" && <GitPanel />}
        {tab === "config" && <ConfigStatusPanel />}
        {tab === "localModels" && <LocalModelsPanel />}
      </TabContent>
    </PageContainer>
  );
}
