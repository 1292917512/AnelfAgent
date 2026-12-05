import { useRouteTab } from "@/hooks/useRouteTab";
import { lazy, Suspense } from "react";
import { useSearchParams } from "react-router-dom";
import { PageSkeleton } from "@/components/common/AsyncState";
import { useTranslation } from "react-i18next";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { cn } from "@/lib/utils";
import { Activity, HardDrive, Target, MessageSquare, StickyNote, Users, Database, Network, CalendarDays, BookOpen, Waypoints, ScrollText } from "lucide-react";
import { OverviewPanel } from "@/pages/memory/OverviewPanel";
import { STMPanel } from "@/pages/memory/STMPanel";
import { LTMPanel } from "@/pages/memory/LTMPanel";
import { GoalsPanel } from "@/pages/memory/GoalsPanel";
import { ConvPanel } from "@/pages/memory/ConvPanel";
import { EntityPanel } from "@/pages/memory/EntityPanel";
import { NotesPanel } from "@/pages/memory/NotesPanel";
import { RulesPanel } from "@/pages/memory/RulesPanel";
import { DailyNotesPanel } from "@/pages/memory/DailyNotesPanel";
import { DocsPanel } from "@/pages/memory/DocsPanel";
const CogneePanel = lazy(() => import("@/pages/memory/cognee/CogneePanel").then((module) => ({ default: module.CogneePanel })));
const RecallPolicyPanel = lazy(() => import("@/pages/memory/RecallPolicyPanel").then((module) => ({ default: module.RecallPolicyPanel })));
const RecallTester = lazy(() => import("@/pages/memory/RecallTester").then((module) => ({ default: module.RecallTester })));
const GraphPanel = lazy(() => import("@/pages/memory/graph/GraphPanel").then((module) => ({ default: module.GraphPanel })));

type MemTab = "overview" | "recall" | "stm" | "goals" | "conv" | "notes" | "daily" | "docs" | "entity" | "ltm" | "graph" | "cognee" | "rules";

/** 工作区式面板（列表 + 内容区）：md 及以上占满视口剩余高度，内部滚动 */
const FULL_HEIGHT_TABS = new Set<MemTab>(["notes", "rules"]);

export default function Memory() {
  const { t } = useTranslation("memory");
  const [tab, setTab] = useRouteTab<MemTab>(["overview", "recall", "stm", "goals", "conv", "notes", "daily", "docs", "entity", "ltm", "graph", "cognee", "rules"], "overview");
  const [params] = useSearchParams();
  const readingConversation = tab === "conv" && params.has("scope_id") && params.has("scope_type");

  const TAB_KEYS: TabItem<MemTab>[] = [
    { key: "overview", label: t("tabs.overview"), icon: Activity },
    { key: "recall", label: t("settings:recallPolicy.title"), icon: Activity },
    { key: "stm", label: t("tabs.stm"), icon: HardDrive },
    { key: "goals", label: t("tabs.goals"), icon: Target },
    { key: "conv", label: t("tabs.conv"), icon: MessageSquare },
    { key: "notes", label: t("tabs.notes"), icon: StickyNote },
    { key: "rules", label: t("tabs.rules"), icon: ScrollText },
    { key: "daily", label: t("tabs.daily"), icon: CalendarDays },
    { key: "docs", label: t("tabs.docs"), icon: BookOpen },
    { key: "entity", label: t("tabs.entity"), icon: Users },
    { key: "ltm", label: t("tabs.ltm"), icon: Database },
    { key: "graph", label: t("tabs.graph"), icon: Waypoints },
    { key: "cognee", label: t("tabs.cognee"), icon: Network },
  ];

  return (
    <PageContainer className={readingConversation ? "h-full min-h-[27rem]" : "min-h-full"}>
      {!readingConversation && <PageIntro />}
      {!readingConversation && <TabBar tabs={TAB_KEYS} activeTab={tab} onChange={setTab} />}
      <div className={cn(readingConversation && "min-h-0 flex-1", FULL_HEIGHT_TABS.has(tab) && "md:flex-1 md:min-h-0 md:flex md:flex-col")}>
        {tab === "overview" && <OverviewPanel />}
        {tab === "recall" && <Suspense fallback={<PageSkeleton />}><div className="space-y-4">
          <RecallPolicyPanel /><RecallTester />
        </div></Suspense>}
        {tab === "stm" && <STMPanel />}
        {tab === "goals" && <GoalsPanel />}
        {tab === "conv" && <ConvPanel />}
        {tab === "notes" && <NotesPanel />}
        {tab === "rules" && <RulesPanel />}
        {tab === "daily" && <DailyNotesPanel />}
        {tab === "docs" && <DocsPanel />}
        {tab === "entity" && <EntityPanel />}
        {tab === "ltm" && <LTMPanel />}
        {tab === "graph" && <Suspense fallback={<PageSkeleton />}><GraphPanel /></Suspense>}
        {tab === "cognee" && <Suspense fallback={<PageSkeleton />}><CogneePanel /></Suspense>}
      </div>
    </PageContainer>
  );
}
