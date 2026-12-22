/** 频道清单按需初始化，登录和设置组件仍由各频道独立懒加载。 */
import { lazy, type ComponentType, type LazyExoticComponent, type ReactNode } from "react";
import { channelPluginLoaders } from "@/generated/channel-plugins";
import { isChunkLoadError } from "./chunk-recovery";
import type { ConfigMetaItem } from "@/lib/types";

export interface ChannelSettingsProps {
  items: ConfigMetaItem[];
  value: (item: ConfigMetaItem) => unknown;
  update: (item: ConfigMetaItem, value: unknown) => void;
  field: (item: ConfigMetaItem, label?: string) => ReactNode;
  status: string;
  busy: boolean;
  dirty: boolean;
  apply: (connect: boolean) => Promise<void>;
}

/** 频道插件清单（index.ts 的默认导出） */
export interface ChannelPlugin {
  /** 登录组件（频道卡片头部的登录入口，如扫码/账密登录） */
  login?: () => Promise<{ default: ComponentType<{ compact?: boolean }> }>;
  /** 频道卡片展开区的自定义面板（如直播模式面板） */
  panel?: () => Promise<{ default: ComponentType }>;
  /** 频道专属配置表单，使用宿主的 schema、草稿与保存流程。 */
  settings?: () => Promise<{ default: ComponentType<ChannelSettingsProps> }>;
  /** 从频道列表/测试面板隐藏（由模块贡献清单提供独立管理入口） */
  hiddenInChannelList?: boolean;
}

const plugins = new Map<string, ChannelPlugin>();

export const CHANNEL_LOGIN_COMPONENTS: Record<
  string,
  LazyExoticComponent<ComponentType<{ compact?: boolean }>>
> = {};
export const CHANNEL_PANEL_COMPONENTS: Record<string, LazyExoticComponent<ComponentType>> = {};
export const CHANNEL_SETTINGS_COMPONENTS: Record<string, LazyExoticComponent<ComponentType<ChannelSettingsProps>>> = {};

let initialization: Promise<void> | undefined;
export function initChannelPlugins(): Promise<void> {
  return initialization ??= loadChannelPlugins();
}

async function loadChannelPlugins(): Promise<void> {
  let chunkError: unknown;
  await Promise.all(
    Object.entries(channelPluginLoaders).map(async ([key, load]) => {
      try {
        const mod = await load();
        plugins.set(key, mod.default);
      } catch (error) {
        if (isChunkLoadError(error)) chunkError = error;
        console.error(`[channel-plugins] 频道插件加载失败已跳过: ${key}`, error);
      }
    }),
  );
  if (!plugins.size && chunkError) throw chunkError;
  for (const [key, plugin] of plugins) {
    if (plugin.login) {
      CHANNEL_LOGIN_COMPONENTS[key] = lazy(plugin.login);
    }
    if (plugin.panel) {
      CHANNEL_PANEL_COMPONENTS[key] = lazy(plugin.panel);
    }
    if (plugin.settings) CHANNEL_SETTINGS_COMPONENTS[key] = lazy(plugin.settings);
  }
}

/** 频道是否应从频道列表/测试面板隐藏。 */
export function isChannelHidden(channelKey: string): boolean {
  return plugins.get(channelKey)?.hiddenInChannelList === true;
}
