import { Suspense } from "react";
import { useTranslation } from "react-i18next";
import { Power, Settings2 } from "lucide-react";
import type { ConfigMetaItem, ConfigValues } from "@/lib/types";
import { ChannelCardHeader } from "./ChannelCardHeader";
import { cn } from "@/lib/utils";
import { ConfigField } from "./ConfigField";
import { CHANNEL_LOGIN_COMPONENTS, CHANNEL_PANEL_COMPONENTS, CHANNEL_SETTINGS_COMPONENTS, type ChannelSettingsProps } from "@/lib/channel-plugins";
import { Button } from "@/components/ui";

/** 未注册为频道的配置组卡片（可启用 + 配置表单） */
export function UnmatchedGroupCard({
  channelKey,
  settings,
  configs,
  values,
  isOpen,
  toggling,
  busy,
  onToggleExpand,
  onStart,
  onUpdateVal,
}: {
  channelKey: string;
  settings: ChannelSettingsProps;
  configs: ConfigMetaItem[];
  values: ConfigValues;
  isOpen: boolean;
  toggling: boolean;
  busy: boolean;
  onToggleExpand: () => void;
  onStart: () => void;
  onUpdateVal: (key: string, val: unknown) => void;
}) {
  const { t } = useTranslation("channels");
  // 未注册频道同样可携带插件登录入口与专属面板（如扫码登录在启用前可用）
  const PluginLogin = CHANNEL_LOGIN_COMPONENTS[channelKey];
  const PluginPanel = CHANNEL_PANEL_COMPONENTS[channelKey];
  const PluginSettings = CHANNEL_SETTINGS_COMPONENTS[channelKey];
  return (
    <article className={cn("resource-card", isOpen && "col-span-full")}>
      <div>
        <ChannelCardHeader channelKey={channelKey} name={t(`config:sections.adapter/${channelKey}`, { defaultValue: channelKey })}
          status="stopped" statusLabel={t("notEnabled")} count={configs.length} open={isOpen} onOpen={onToggleExpand} />
        <div className="channel-card-actions">
          {isOpen && PluginLogin && (
            <Suspense fallback={null}>
              <PluginLogin compact />
            </Suspense>
          )}
          {PluginSettings ? (!isOpen && <Button variant="primary" size="sm" onClick={onToggleExpand}>
            <Settings2 size={14} />{t("setupChannel")}</Button>) : <button
            onClick={onStart}
            disabled={busy}
            className={cn(
              "flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-xl border transition-colors disabled:opacity-70",
              toggling
                ? "border-border text-warn bg-warn-subtle cursor-wait"
                : "border-[rgba(34,197,94,0.3)] text-ok hover:bg-ok-subtle",
            )}
          >
            <Power size={14} className={toggling ? "animate-spin" : ""} />
            {toggling ? t("starting") : t("start")}
          </button>}
        </div>
      </div>
      {isOpen && (
        <div className="border-t border-border p-4 space-y-4">
          {PluginPanel && (
            <Suspense fallback={null}>
              <PluginPanel />
            </Suspense>
          )}
          {PluginSettings ? <Suspense fallback={null}><PluginSettings {...settings} /></Suspense> : <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {configs.map((meta) => (
              <ConfigField key={meta.key} meta={meta} prefix={`${channelKey}_`}
                value={values[meta.key]} onChange={(v) => onUpdateVal(meta.key, v)} />
            ))}
          </div>}
        </div>
      )}
    </article>
  );
}
