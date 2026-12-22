import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { QueryError } from "./components/common/AsyncState";
import { getInitialTheme } from "./stores/app-store";
import { canOpenApp, useAuthStore } from "./stores/auth-store";
import { toast } from "./stores/toast-store";
import { apiErrorMessage, setApiErrorHandler, setUnauthorizedHandler } from "./lib/api";
import { createQueryClient } from "./lib/query-client";
import { preloadInitialPage } from "./lib/core-routes";
import { contributionNamespaces, getUiContributions, initUiContributions } from "./lib/ui-contribution-registry";
import { recoverChunk } from "./lib/chunk-recovery";
import i18n, { i18nReady, loadViewLocales } from "./i18n";
import "./styles/globals.css";

const queryClient = createQueryClient();
setApiErrorHandler((error) => toast.error(apiErrorMessage(error, i18n.t("requestFailed"))));
setUnauthorizedHandler(() => {
  queryClient.clear();
  useAuthStore.getState().expireSession();
});
window.addEventListener("vite:preloadError", (event) => {
  if (recoverChunk()) event.preventDefault();
});
const theme = getInitialTheme();
document.documentElement.dataset.theme = theme;
document.documentElement.classList.toggle("dark", theme === "dark");

async function bootstrap() {
  const container = document.getElementById("root");
  if (!container) throw new Error("Application root is missing");
  const root = createRoot(container);
  root.render(<div role="status" aria-busy="true" className="flex min-h-dvh items-center justify-center text-sm text-muted">{i18n.t("loading")}</div>);
  try {
    void useAuthStore.getState().checkAuth().then(() => {
      if (canOpenApp(useAuthStore.getState())) preloadInitialPage();
    });
    const navigation = initUiContributions().then(() =>
      loadViewLocales(contributionNamespaces(getUiContributions("app.routes"))));
    await Promise.all([i18nReady, navigation]);
    root.render(<StrictMode><QueryClientProvider client={queryClient}><App /></QueryClientProvider></StrictMode>);
  } catch (error) {
    root.render(<div className="mx-auto max-w-xl p-8"><QueryError error={error} retry={() => location.reload()} /></div>);
  }
}
void bootstrap();
