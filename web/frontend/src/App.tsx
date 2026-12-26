import { Suspense, useEffect, useState } from "react";
import { createBrowserRouter, RouterProvider, useLocation } from "react-router-dom";
import { FileDraftLifecycle } from "./components/layout/FileDraftLifecycle";
import { Layout } from "./components/layout/Layout";
import { AuthGate } from "./components/AuthGate";
import { Toaster } from "./components/ui/Toast";
import { CommandPaletteHost } from "./components/palette/CommandPaletteHost";
import { useChatStore } from "./stores/chat-store";
import { useThinkingStore } from "./stores/thinking-store";
import { useAppStore } from "./stores/app-store";
import { configApi, warnApiError } from "./lib/api";
import { CORE_ROUTES, WEBUI_BASE } from "./lib/core-routes";
import { RouteErrorBoundary } from "./components/RouteErrorBoundary";
import { PageSkeleton } from "./components/common/AsyncState";
import { NotFound } from "./components/layout/NotFound";
import { QueryErrorResetBoundary, useQueryClient } from "@tanstack/react-query";
import { refreshBusyRuntime } from "./lib/runtime-queries";
import { refreshModelState } from "./lib/model-queries";
import { UnsavedChangesProvider } from "./components/common/UnsavedChanges";
import { UiCommandHost } from "./components/workbench/UiCommandHost";
import { getUiContributions } from "./lib/ui-contribution-registry";

function ApplicationLayout() {
  return <UnsavedChangesProvider><FileDraftLifecycle /><Layout /><CommandPaletteHost /><UiCommandHost /></UnsavedChangesProvider>;
}

function PageBoundary({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  return (
    <QueryErrorResetBoundary>
      {({ reset }) => <RouteErrorBoundary key={location.pathname} onReset={reset}>
        <Suspense fallback={<PageSkeleton />}>{children}</Suspense>
      </RouteErrorBoundary>}
    </QueryErrorResetBoundary>
  );
}

export function createAppRoutes() {
  return [{
    element: <ApplicationLayout />,
    children: [
      ...CORE_ROUTES.map(({ path, page: { Component: Page } }) => ({ path, element: <PageBoundary><Page /></PageBoundary> })),
      ...getUiContributions("app.routes").map(({ path, Component: Page }) => ({ path, element: <PageBoundary><Page /></PageBoundary> })),
      { path: "*", element: <NotFound /> },
    ],
  }];
}

function AuthenticatedApp() {
  const [router] = useState(() => createBrowserRouter(createAppRoutes(), { basename: WEBUI_BASE }));
  const client = useQueryClient();
  useEffect(() => {
    useChatStore.getState().startSSE(() => refreshBusyRuntime(client), () => void refreshModelState(client));
    return () => { useChatStore.getState().stopSSE(); useThinkingStore.getState().shutdown(); };
  }, [client]);
  const setConfig = useAppStore((state) => state.setConfig);
  useEffect(() => {
    configApi.webui().then(({ data }) => setConfig({ branding: data.branding })).catch(warnApiError);
  }, [setConfig]);
  return <RouterProvider router={router} />;
}

export default function App() {
  return <><AuthGate><AuthenticatedApp /></AuthGate><Toaster /></>;
}
