import { Suspense } from "react";
import { useTranslation } from "react-i18next";
import { Power, RefreshCw, RotateCcw, Settings2, Blocks, Wifi, WifiOff } from "lucide-react";
import type { AdapterInfo, ConfigMetaItem, ConfigValues } from "@/lib/types";
import { ProviderKeysPanel } from "@/components/common/ProviderKeysPanel";
import { ChannelCardHeader } from "./ChannelCardHeader";
import { cn } from "@/lib/utils";
import { ChannelWebView } from "./ChannelWebView";
import { ConfigField } from "./ConfigField";
import { CHANNEL_LOGIN_COMPONENTS, CHANNEL_PANEL_COMPONENTS, CHANNEL_SETTINGS_COMPONENTS, type ChannelSettingsProps } from "@/lib/channel-plugins";
import { Button } from "@/components/ui";

/** 单个频道卡片：头部状态行 + 展开后的连接状态 / WebView / 配置表单 */
export function AdapterCard({
  adapter: a,
  settings,
  isOpen,
  configs,
  values,
  toggling,
  busy,
  reloadDisabled,
  reloading,
  onReload,
  onToggleExpand,
  onToggle,
  onOpenTools,
  onUpdateVal,
  onResetDefaults,
}: {
  adapter: AdapterInfo;
  settings: ChannelSettingsProps;
  isOpen: boolean;
  configs: ConfigMetaItem[];
  values: ConfigValues;
  toggling: boolean;
  busy: boolean;
  reloadDisabled: boolean;
  reloading: boolean;
  onReload: () => void;
  onToggleExpand: () => void;
  onToggle: () => void;
  onOpenTools?: (channel: { key: string; name: string }) => void;
  onUpdateVal: (key: string, val: unknown) => void;
  onResetDefaults: () => void;
}) {
  const { t } = useTranslation("channels");
  const isRunning = ["running", "starting", "reconnecting"].includes(a.status);
  // 频道插件（channels/<id>/frontend/）提供登录入口与自定义面板，核心零硬编码
  const PluginLogin = CHANNEL_LOGIN_COMPONENTS[a.key];
  const PluginPanel = CHANNEL_PANEL_COMPONENTS[a.key];
  const PluginSettings = CHANNEL_SETTINGS_COMPONENTS[a.key];
  const modeMeta = configs.find(item => item.key.endsWith("_ws_mode"));
  const currentMode = modeMeta ? values[modeMeta.key] ?? modeMeta.value : undefined;
  return (
    <article className={cn("resource-card", isOpen && "col-span-full")}>
      <div>
        <ChannelCardHeader channelKey={a.key} name={a.name} status={a.status} statusLabel={a.status_display}
          count={configs.length} open={isOpen} onOpen={onToggleExpand} />
        <div className="channel-card-actions">
          {isOpen && PluginLogin && (
            <Suspense fallback={null}>
              <PluginLogin compact />
            </Suspense>
          )}
          {onOpenTools && (
            <Button size="sm" onClick={() => onOpenTools({ key: a.key, name: a.name })}
              title={t("tools.openTools")}>
              <Blocks size={14} />
              {t("tools.openTools")}
            </Button>
          )}
          <Button size="sm" aria-label={t("reloadChannel", { name: a.name })} title={t("reloadChannel", { name: a.name })} onClick={onReload} disabled={reloadDisabled} loading={reloading}>
            {!reloading && <RefreshCw size={14} />}{t("reloadOne")}
          </Button>
          {PluginSettings && !isRunning ? (!isOpen &&
            <Button variant="primary" size="sm" onClick={onToggleExpand}><Settings2 size={14} />{t("setupChannel")}</Button>
          ) : <Button size="sm" onClick={onToggle} disabled={busy} loading={toggling}
            className={cn(
              toggling
                ? "border-border text-warn bg-warn-subtle cursor-wait"
                : isRunning
                  ? "border-[rgba(239,68,68,0.3)] text-danger hover:bg-danger-subtle"
                  : "border-[rgba(34,197,94,0.3)] text-ok hover:bg-ok-subtle",
            )}>
            {!toggling && <Power size={14} />}
            {toggling ? (isRunning ? t("stopping") : t("starting")) : isRunning ? t("stop") : t("start")}
          </Button>}
        </div>
      </div>

      {/* Expanded: status + config */}
      {isOpen && (
        <div className="border-t border-border p-4 space-y-4">
          {/* Connection status panel */}
          {a.detail && (
            <div className={cn(
              "flex items-center gap-3 px-3 py-2.5 rounded-md text-xs font-mono",
              (a.online || a.ws_connected)
                ? "bg-ok-subtle text-ok border border-[rgba(34,197,94,0.2)]"
                : a.status === "running" || a.status === "reconnecting"
                  ? "bg-warn-subtle text-warn border border-[rgba(245,158,11,0.2)]"
                  : "bg-secondary text-muted border border-border"
            )}>
              {(a.online || a.ws_connected) ? <Wifi size={14} /> : <WifiOff size={14} />}
              <span>{a.detail}</span>
              {a.self_id && (
                <span className="ml-auto text-[10px] opacity-70">bot: {a.self_id}</span>
              )}
            </div>
          )}

          <ProviderKeysPanel owner={`channel:${a.key}`} />

          {/* Embedded WebUI iframe */}
          <ChannelWebView channelKey={a.key} configs={configs} values={values} />

          {/* 频道插件自定义面板（如 AcFun 直播模式面板） */}
          {PluginPanel && (
            <Suspense fallback={null}>
              <PluginPanel />
            </Suspense>
          )}

          {PluginSettings ? <Suspense fallback={null}><PluginSettings {...settings} /></Suspense> : configs.length > 0 ? (
            <>
              <div className="flex items-center justify-between">
                <p className="text-xs font-semibold text-muted uppercase tracking-wider">
                  {t("channelConfig", { name: a.name })}
                </p>
                <button onClick={onResetDefaults}
                  className="flex items-center gap-1 px-2 py-1 text-[11px] text-muted rounded hover:bg-hover transition-colors">
                  <RotateCcw size={12} /> {t("resetDefaults")}
                </button>
              </div>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {configs
                  .filter(meta => !meta.tag || !modeMeta || meta.tag === currentMode)
                  .map((meta) => (
                  <ConfigField key={meta.key} meta={meta} prefix={`${a.key}_`}
                    value={values[meta.key]} onChange={(v) => onUpdateVal(meta.key, v)} />
                ))}
              </div>
            </>
          ) : (
            <p className="text-sm text-muted text-center py-2">
              {t("noConfig")}
            </p>
          )}
        </div>
      )}
    </article>
  );
}
