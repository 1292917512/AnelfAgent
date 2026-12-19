import { useCallback, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { configMetaApi } from "@/lib/api";
import { PageContainer, PageHeader } from "@/components/common/PageContainer";
import { ListFilter, SlidersHorizontal } from "lucide-react";
import { configCatalog } from "./config/configTree";
import { ConfigResults } from "./config/ConfigResults";
import { LoadingBlock } from "@/components/ui/Spinner";
import { QueryError } from "@/components/common/AsyncState";
import type { ConfigMetaItem } from "@/lib/types";
import { ConfigSidebar } from "@/pages/config/ConfigSidebar";
import { ConfigGroupPicker } from "@/pages/config/ConfigGroupPicker";
import { ConfigSearchInput } from "@/pages/config/ConfigSearchInput";
import { ConfigSection } from "@/pages/config/ConfigSection";
import { ConfigDetailDrawer } from "@/pages/config/ConfigDetailDrawer";
import { ConversationWindowRow } from "@/pages/config/ConversationWindowRow";
import { NetworkDiagnostics } from "@/pages/config/NetworkDiagnostics";
import { useConfigFocus } from "@/hooks/useConfigFocus";
import { configItemId } from "@/lib/config-navigation";
import { cn } from "@/lib/utils";

/** 对话窗口复合行收编的键（一行配置：总条数 + 保留比例滑条） */
const WINDOW_KEYS = new Set(["max_conversation_size", "conversation_raw_keep_percent"]);

export default function Config() {
  const { t, i18n } = useTranslation(["config", "common"]);
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  // 同一历史项中的查询替换保留输入框，浏览器返回或进入其他配置链接时从 URL 恢复。
  const searchEntry: string = location.state?.configSearchEntry ?? location.key;
  const focusKey = searchParams.get("key");
  const activeGroup = searchParams.get("group");
  const setActiveGroup = useCallback((group: string) => setSearchParams((current) => {
    const next = new URLSearchParams(current);
    next.set("group", group);
    next.delete("key");
    next.delete("q");
    next.delete("configured");
    return next;
  }), [setSearchParams]);
  const configured = !focusKey && searchParams.get("configured") === "1";
  const toggleConfigured = () => setSearchParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("key");
    if (configured) next.delete("configured"); else next.set("configured", "1");
    return next;
  });
  const query = focusKey ? "" : searchParams.get("q") ?? "";
  const setQuery = (value: string) => setSearchParams((current) => {
    const next = new URLSearchParams(current);
    if (value) next.set("q", value); else next.delete("q");
    next.delete("key");
    return next;
  }, { replace: true, state: { ...location.state, configSearchEntry: searchEntry } });
  const [detailKey, setDetailKey] = useState<string | null>(null);
  const openDetail = useCallback((item: ConfigMetaItem) => setDetailKey(item.key), [setDetailKey]);
  const { data, isPending, error, refetch } = useQuery({
    queryKey: ["configMeta"],
    queryFn: () => configMetaApi.list().then((r) => r.data),
    throwOnError: false,
  });
  const labels = i18n.getResourceBundle(i18n.resolvedLanguage ?? i18n.language, "config");
  const catalog = useMemo(() => configCatalog(data?.groups ?? [], labels), [data, labels]);
  const detail = detailKey ? catalog.byKey.get(detailKey) : undefined;
  const searching = configured || query.trim().length > 0;
  useConfigFocus(focusKey, !!data && !searching, data);
  const matches = useMemo(() => searching ? catalog.search(query, configured) : [], [catalog, searching, query, configured]);
  const currentGroup = focusKey ? catalog.byKey.get(focusKey)?.section : catalog.byGroup.get(activeGroup ?? "") ?? catalog.first;

  // 对话窗口复合行：当前分组同时含两个窗口键时收编为一行
  const windowItems = useMemo(() => {
    const items = currentGroup?.items ?? [];
    const sizeItem = items.find((i) => i.key === "max_conversation_size");
    const percentItem = items.find((i) => i.key === "conversation_raw_keep_percent");
    return sizeItem && percentItem ? { sizeItem, percentItem } : null;
  }, [currentGroup]);

  return (
    <PageContainer>
      <PageHeader
        icon={<SlidersHorizontal size={22} />}
        title={t("title")}
        subtitle={t("subtitle")}
        actions={data && <div className="config-counts">
          <span>{t("groupTotal", { count: catalog.byGroup.size })}</span>
          <span>{t("itemTotal", { count: catalog.total })}</span>
        </div>}
      />

      {error && <QueryError error={error} retry={() => void refetch()} />}
      {isPending ? <LoadingBlock /> : data && <div className="flex items-start gap-5">
        <aside className="hidden shrink-0 self-stretch md:block">
          <ConfigSidebar tree={catalog.tree} active={searching ? null : currentGroup?.group ?? null} onSelect={setActiveGroup} />
        </aside>

        <div className="min-w-0 flex-1 space-y-4">
          <div className="config-filters">
            <ConfigSearchInput key={searchEntry} initialQuery={query} onSearch={setQuery} />
            {(configured || catalog.configured > 0) && <button type="button" className="filter-chip" aria-pressed={configured}
              title={t("configuredHint")} onClick={toggleConfigured}>
              <ListFilter size={16} />{t("configured", { count: catalog.configured })}
            </button>}
          </div>
          {!searching && <ConfigGroupPicker tree={catalog.tree} active={currentGroup} onSelect={setActiveGroup} />}

          {searching ? (
            <ConfigResults key={JSON.stringify([query, configured])} matches={matches} onSelect={setActiveGroup} onOpenDetail={openDetail} />
          ) : currentGroup ? (
            <section key={currentGroup.group} className="space-y-3">
              <h2 className="config-section-title hidden md:flex">
                <span>{currentGroup.moduleLabel}</span>
                {currentGroup.label}
                <small>{currentGroup.items.length}</small>
              </h2>
              {currentGroup.group === "network/proxy" && <NetworkDiagnostics />}
              {windowItems && (
                <div
                  id={configItemId(focusKey && WINDOW_KEYS.has(focusKey) ? focusKey : "max_conversation_size")}
                  tabIndex={-1}
                  className={cn(focusKey && WINDOW_KEYS.has(focusKey) && "rounded-md ring-2 ring-accent/40")}
                >
                  <ConversationWindowRow
                    sizeItem={windowItems.sizeItem}
                    percentItem={windowItems.percentItem}
                  />
                </div>
              )}
              <ConfigSection
                key={focusKey ? location.key : currentGroup.group}
                items={windowItems ? currentGroup.items.filter((item) => !WINDOW_KEYS.has(item.key)) : currentGroup.items}
                focusKey={focusKey}
                onOpenDetail={openDetail}
              />
            </section>
          ) : focusKey ? (
            <p role="alert" className="py-8 text-sm text-warn">{t("navigation.missing", { key: focusKey })}</p>
          ) : <p role="status" className="py-8 text-center text-sm text-muted">{t("empty")}</p>}
        </div>
      </div>}
      <ConfigDetailDrawer item={detail?.item ?? null} group={detail?.section.group} onClose={() => setDetailKey(null)} />
    </PageContainer>
  );
}
