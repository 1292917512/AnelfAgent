import { initChannelPlugins } from "./channel-plugins";
import { loadViewLocales } from "@/i18n";
import { lazy, type ComponentType } from "react";
import { matchRoutes } from "react-router-dom";
import { AudioLines, Brain, Cpu, Database, Eye, GraduationCap, HeartPulse, LayoutDashboard, ListChecks, MessageCircle, Plug, Radio, ScanText, Search, Settings, Shield, SlidersHorizontal, Tags, UserCircle, Waypoints, Webhook, Workflow, Wrench, type LucideIcon } from "lucide-react";

export type NavigationGroup = "workspace" | "agent" | "capabilities" | "system";

export interface CoreRoute {
  path: string;
  label: string;
  description?: string;
  icon: LucideIcon;
  group: NavigationGroup;
  page: ReturnType<typeof lazyPage>;
  navigation?: boolean;
  mobile?: boolean;
  workspace?: boolean;
}

export const WEBUI_BASE = "/webui";

/** 冷启动命中路由和 React.lazy 共用同一次加载，异常仍由页面边界处理。 */
function lazyPage(load: () => Promise<{ default: ComponentType }>, namespace?: string, prepare?: () => Promise<void>) {
  let pending: ReturnType<typeof load> | undefined;
  const preload = () => pending ??= Promise.all([
    load(), namespace && loadViewLocales([namespace]), prepare?.(),
  ]).then(([page]) => page);
  return { Component: lazy(preload), preload };
}

export function preloadInitialPage() {
  const match = matchRoutes(CORE_ROUTES, window.location, WEBUI_BASE)?.[0];
  void match?.route.page.preload().catch((error: unknown) => console.debug("[route]", error));
}

export const CORE_ROUTES: CoreRoute[] = [
  { path: "/", label: "chat", icon: MessageCircle, group: "workspace", page: lazyPage(() => import("@/pages/Chat")), mobile: true, workspace: true },
  { path: "/dashboard", label: "dashboard", icon: LayoutDashboard, group: "workspace", page: lazyPage(() => import("@/pages/Dashboard")), mobile: true },
  { path: "/tasks", label: "tasks", icon: ListChecks, group: "workspace", page: lazyPage(() => import("@/pages/Tasks"), "appconfig"), mobile: true },
  { path: "/workflow", label: "workflow", icon: Waypoints, group: "workspace", page: lazyPage(() => import("@/pages/Workflow"), "workflow") },
  { path: "/models", label: "models", icon: Cpu, group: "agent", page: lazyPage(() => import("@/pages/Models")) },
  { path: "/personas", label: "personas", icon: UserCircle, group: "agent", page: lazyPage(() => import("@/pages/Personas"), "personas") },
  { path: "/memory", label: "memory", icon: Brain, group: "agent", page: lazyPage(() => import("@/pages/Memory"), "memory"), mobile: true },
  { path: "/skills", label: "skills", icon: GraduationCap, group: "agent", page: lazyPage(() => import("@/pages/Skills")) },
  { path: "/heartbeat", label: "heartbeat", icon: HeartPulse, group: "agent", page: lazyPage(() => import("@/pages/Heartbeat"), "heartbeat") },
  { path: "/thinking", label: "thinking", icon: Workflow, group: "agent", page: lazyPage(() => import("@/pages/Thinking")), workspace: true },
  { path: "/context", label: "context", icon: ScanText, group: "agent", page: lazyPage(() => import("@/pages/Context")), workspace: true },
  { path: "/tools", label: "tools", icon: Wrench, group: "capabilities", page: lazyPage(() => import("@/pages/Tools")) },
  { path: "/mcp", label: "mcp", icon: Plug, group: "capabilities", page: lazyPage(() => import("@/pages/Mcp"), "mcp") },
  { path: "/channels", label: "channels", icon: Radio, group: "capabilities", page: lazyPage(() => import("@/pages/Channels"), "channels", initChannelPlugins) },
  { path: "/vision", label: "vision", icon: Eye, group: "capabilities", page: lazyPage(() => import("@/pages/Vision"), "vision") },
  { path: "/sound", label: "sound", icon: AudioLines, group: "capabilities", page: lazyPage(() => import("@/pages/Sound"), "sound") },
  { path: "/retrieval", label: "retrieval", icon: Search, group: "capabilities", page: lazyPage(() => import("@/pages/Retrieval"), "retrieval") },
  { path: "/tags", label: "tags", icon: Tags, group: "capabilities", page: lazyPage(() => import("@/pages/Tags"), "tags") },
  { path: "/approvals", label: "approvals", icon: Shield, group: "system", page: lazyPage(() => import("@/pages/Approvals"), "approvals") },
  { path: "/data", label: "data", icon: Database, group: "system", page: lazyPage(() => import("@/pages/Data"), "data") },
  { path: "/hooks", label: "hooks", icon: Webhook, group: "system", page: lazyPage(() => import("@/pages/Hooks")) },
  { path: "/config", label: "config", icon: SlidersHorizontal, group: "system", page: lazyPage(() => import("@/pages/Config"), "config", initChannelPlugins) },
  { path: "/settings", label: "settings", icon: Settings, group: "system", page: lazyPage(() => import("@/pages/Settings"), "appconfig") },
  { path: "/entities/:name", label: "entity", icon: Wrench, group: "capabilities", page: lazyPage(() => import("@/pages/EntityDetail"), "entities"), navigation: false },
];
