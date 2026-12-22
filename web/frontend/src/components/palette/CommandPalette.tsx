import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Command } from "cmdk";
import { Search } from "lucide-react";
import { useAppStore } from "@/stores/app-store";
import { useWorkbenchStore } from "@/stores/workbench-store";
import { PaletteResults } from "./PaletteResults";
import { PaletteActions } from "./PaletteActions";
import { groupCls, itemCls } from "./paletteStyles";
import { getNavigation } from "@/lib/navigation";
import { searchApi } from "@/lib/api";
import { PaletteConfig } from "./PaletteConfig";
import { paletteFilter } from "./paletteFilter";
import type { GlobalSearchResult } from "@/lib/types";

/** 全局命令面板（⌘K / Ctrl+K）：页面导航 + 快捷操作 + 全局搜索 */
export function CommandPalette() {
  const open = useAppStore((s) => s.paletteOpen);
  const setOpen = useAppStore((s) => s.setPaletteOpen);

  const [query, setQuery] = useState("");
  const [results, setResults] = useState<GlobalSearchResult | null>(null);
  const seqRef = useRef(0);
  const [searchState, setSearchState] = useState<"idle" | "loading" | "error">("idle");

  const navigate = useNavigate();
  const { t } = useTranslation("palette");
  const { t: tNav } = useTranslation("nav");

  // 全局搜索（防抖 300ms，乱序响应按序号丢弃）
  useEffect(() => {
    const seq = ++seqRef.current;
    const q = query.trim();
    if (!open) return;
    if (q.length < 2) {
      setResults(null);
      setSearchState("idle");
      return;
    }
    setResults(null);
    setSearchState("loading");
    const controller = new AbortController();
    const timer = setTimeout(() => {
      searchApi
        .global(q, 5, controller.signal)
        .then((r) => {
          if (seq === seqRef.current) { setResults({ ...r.data, query: q }); setSearchState("idle"); }
        })
        .catch(() => {
          if (seq === seqRef.current && !controller.signal.aborted) { setResults(null); setSearchState("error"); }
        });
    }, 300);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query, open]);

  const close = () => setOpen(false);
  const navItems = getNavigation();

  /** 跳转并关闭面板 */
  const go = (path: string) => {
    close();
    navigate(path);
  };

  /** 打开聊天页的全局搜索面板 */
  const openSearchPanel = (q: string) => {
    close();
    navigate("/");
    useWorkbenchStore.getState().openPanel("search", q);
  };

  const hasResults =
    results?.query === query.trim() &&
    (results.memory.length > 0 ||
      results.conversations.length > 0 ||
      results.logs.length > 0 ||
      !!results.unavailable?.length ||
      results.files.length > 0);

  return (
    <Command label={t("label")} filter={paletteFilter} loop className="flex min-h-0 flex-col">
      <div className="integrated-field palette-search flex items-center gap-3 px-4 border-b border-border">
        <Search size={16} className="shrink-0 text-muted" />
        <Command.Input
          autoFocus
          value={query}
          onValueChange={setQuery}
          placeholder={t("placeholder")}
          className="w-full bg-transparent py-3 text-sm text-foreground outline-none placeholder:text-muted"
        />
        <kbd className="shrink-0 rounded border border-border bg-elevated px-1.5 py-0.5 text-[10px] font-mono text-muted">
          ESC
        </kbd>
      </div>

      {searchState !== "idle" && <p role={searchState === "error" ? "alert" : "status"} className="px-4 py-2 text-xs text-muted">{t(searchState === "loading" ? "searching" : "searchFailed")}</p>}
      {!!results?.unavailable?.length && <p role="status" className="px-4 py-2 text-xs text-muted">{t("searchPartial")}</p>}
      <Command.List className="min-h-0 max-h-[52dvh] overflow-y-auto overscroll-contain p-2">
        {searchState === "idle" && <Command.Empty className="px-3 py-6 text-center text-sm text-muted">
          {t("empty")}
        </Command.Empty>}

        {hasResults && results && (
          <PaletteResults results={results} onGo={go} onOpenSearchPanel={openSearchPanel} />
        )}

        <Command.Group heading={t("group_nav")} className={groupCls}>
          {navItems.map((item) => {
            const Icon = item.icon;
            const label = tNav(item.label, { defaultValue: item.label });
            return (
              <Command.Item
                key={item.path}
                value={`${label} ${item.path}`}
                keywords={[item.path, item.label]}
                className={itemCls}
                onSelect={() => go(item.path)}
              >
                <Icon size={15} className="shrink-0 text-muted" />
                <span>{label}</span>
                <span className="ml-auto shrink-0 text-[10px] font-mono text-muted">
                  {item.path}
                </span>
              </Command.Item>
            );
          })}
        </Command.Group>

        <PaletteActions onClose={close} onOpenSearchPanel={openSearchPanel} />

        <PaletteConfig open={open} query={query} onGo={go} />
      </Command.List>
    </Command>
  );
}
