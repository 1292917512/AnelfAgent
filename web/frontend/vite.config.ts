import { defineConfig, normalizePath, type Plugin } from "vite";
import { pageLocales } from "./src/i18n/page-locales";
import react from "@vitejs/plugin-react-swc";
import tailwindcss from "@tailwindcss/postcss";
import path from "path";
import fs from "fs";
import { syncEntityPanels, syncModuleLinks } from "./scripts/module-links.mjs";

/**
 * Vite plugin: auto-discover and wire module frontends.
 *
 * Two wire domains (sync logic in scripts/module-links.mjs, single source
 * of truth, also run by the package.json prebuild hook before `tsc -b`):
 *
 * - Entity panels: entities/<name>/panel.tsx (+ panels/ subdir, locales)
 *   → codegen src/generated/entity-panels.ts + entity-panel-locales.ts
 *   (consumed via @entities alias, no symlinks, nothing to commit)
 * - Channel frontends: channels/<id>/frontend/ (whole dir)
 *   → codegen src/generated/channel-plugins.ts (consumed via @channels alias)
 *
 * - build: runs once at buildStart (prebuild 已先行同步，此处兜底)
 * - dev: 入口与语言资源变化时重建清单；组件源码交给 Vite Fast Refresh
 */
function moduleFrontendsPlugin(): Plugin {
  const root = path.resolve(__dirname, "../..");
  const entitiesDir = path.join(root, "entities");
  const channelsDir = path.join(root, "channels");
  let dispose: (() => void) | undefined;

  const syncEntities = () => {
    const generated = syncEntityPanels();
    if (generated.length) {
      console.log(`[entity-panels] generated: ${generated.join(", ")}`);
    }
  };
  const syncChannels = () => {
    const linked = syncModuleLinks();
    if (linked.length) {
      console.log(`[module-frontends] linked: ${linked.join(", ")}`);
    }
  };

  return {
    name: "module-frontends",

    buildStart() {
      syncEntities();
      syncChannels();
    },

    configureServer(server) {
      dispose?.();
      let debounce: ReturnType<typeof setTimeout> | null = null;
      const watchers: fs.FSWatcher[] = [];
      const pending = new Set<() => void>();
      const watch = (dir: string, pattern: RegExp, sync: () => void) => {
        if (!fs.existsSync(dir)) return;
        watchers.push(fs.watch(dir, { recursive: true }, (event, filename) => {
          if (!filename || !pattern.test(normalizePath(filename))) return;
          const file = normalizePath(filename);
          const declaration = /(?:^|\/)(?:contributions\.ts|index\.ts)$/.test(file);
          const locale = /\/locales\/[^/]+\.json$/.test(file);
          if (!declaration && !locale && event !== "rename") return;
          pending.add(sync);
          if (debounce) clearTimeout(debounce);
          debounce = setTimeout(() => {
            for (const update of pending) update();
            pending.clear();
            server.ws.send({ type: "full-reload" });
          }, 200);
        }));
      };
      watch(entitiesDir, /^[^/]+(?:\/(?:panel\.tsx|panels(?:\/.*)?))?$/, syncEntities);
      watch(channelsDir, /^[^/]+(?:\/frontend(?:\/.*)?)?$/, syncChannels);
      dispose = () => {
        if (debounce) clearTimeout(debounce);
        for (const watcher of watchers) watcher.close();
        pending.clear();
      };
    },
    closeBundle() { dispose?.(); },
  };
}

const projectRoot = normalizePath(path.resolve(__dirname, "../.."));
function sharedChunk(id: string): string | undefined {
  if (/\/channels\/[^/]+\/frontend\/index\.tsx?$/.test(id)) return "channel-manifests";
  const local = id.split("/web/frontend/src/")[1];
  if (!local) return;
  if (local.startsWith("components/ui/")
    || /^components\/common\/(TabBar|TabStrip|Card|StatCard|Drawer|Pagination|PagedList)\./.test(local)
    || /^hooks\/use(CopyFeedback|DialogSession|Now|ElementSize|RouteTab)\./.test(local)) return "shared-controls";
  if (/^components\/common\/(MemorySourceLink|RecallEvidencePath|FileVersionDetails)\./.test(local)) return "memory-links";
  if (/^pages\/chat\/render\/(Lightbox|MediaBubble|MediaPreview)\./.test(local)
    || /^components\/(activity\/ToolPresentation|common\/DiffView|skills\/SkillMCPStatus)\./.test(local)
    || /^lib\/(format|reply-reasoning)\./.test(local)) return "activity-content";
}

const vendorChunks: Record<string, readonly string[]> = {
  "icons": ["lucide-react"],
  "i18n-vendor": ["i18next", "react-i18next", "i18next-browser-languagedetector"],
  "query-vendor": ["axios", "@tanstack/react-query"],
  "react-vendor": ["react", "react-dom", "react-router-dom"],
  "ui-vendor": ["@radix-ui", "@floating-ui", "tailwind-merge"],
};

export default defineConfig({
  plugins: [moduleFrontendsPlugin(), react()],
  css: { postcss: { plugins: [tailwindcss()] } },
  base: "/webui/",
  // 保留解析器的模块相对路径，开发服务据此提供 Worker 和 WASM 资源。
  optimizeDeps: { exclude: ["@extend-ai/react-pptx"] },
  resolve: {
    alias: {
      "@": normalizePath(path.resolve(__dirname, "./src")),
      // 实体面板源码真实路径（src/generated 的接入表与核心薄壳引用共用）
      "@entities": normalizePath(path.resolve(projectRoot, "entities")),
      "@channels": normalizePath(path.resolve(projectRoot, "channels")),
    },
    // 必须为 false（默认）：模块源码经 entities|channels/node_modules 解析桥
    // 引用 react 等依赖，preserveSymlinks 会把桥路径当成独立模块 id，打出
    // 第二个 react 副本（useContext 读 null 整站白屏）；统一 realpath 解析
    // 保证全应用单一 react 实例
    preserveSymlinks: false,
  },
  server: {
    port: 3000,
    watch: {
      ignored: [/[/\\]dist(?:\.next|\.old-[^/\\]+)?(?:[/\\]|$)/],
    },
    fs: {
      // 实体面板源码在 vite root 之外（仓库 entities/），dev 需放行仓库根
      allow: [projectRoot],
    },
    proxy: {
      "/api": {
        target: process.env.ANELF_WEBUI_API_TARGET || "http://127.0.0.1:8092",
        changeOrigin: true,
        ws: true,
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          const file = normalizePath(id);
          // 启动器也依赖预加载函数，避免它把带注册副作用的频道入口带进首屏。
          if (id === "\0vite/preload-helper.js") return "module-manifests";
          const locale = file.match(/\/locales\/(zh|en)(?:\/([^/]+))?\.json$/);
          if (locale?.[2] && file.includes("/web/frontend/src/i18n/") && locale[2] !== "common") {
            const group = pageLocales.get(locale[2]);
            return group ? `pages-${group}-${locale[1]}` : `locales-${locale[1]}`;
          }
          if (/\/(?:entities\/[^/]+\/panels|channels\/[^/]+\/frontend)\/contributions\.ts$/.test(file)) return "module-manifests";
          const shared = sharedChunk(file);
          if (shared) return shared;
          for (const [chunk, packages] of Object.entries(vendorChunks)) {
            if (packages.some((name) => file.includes(`/node_modules/${name}/`))) return chunk;
          }
        },
      },
    },
  },
});
