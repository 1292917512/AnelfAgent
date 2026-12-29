import { useDeferredValue, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, SearchX, Store } from "lucide-react";
import { AsyncState } from "@/components/common/AsyncState";
import { usePluginAction } from "./usePluginAction";
import { Inspection, useInspection } from "./Inspection";
import { PluginCard } from "./PluginCard";
import { NetworkConfigLink } from "@/components/common/NetworkSettings";
import { Card } from "@/components/common/Card";
import { Badge, Button, EmptyState, Input, Modal, Select } from "@/components/ui";
import { toast } from "@/stores/toast-store";
import { pluginsApi, refreshPluginViews } from "./api";
import type { MarketplacePluginEntry } from "./types";

const firstPage = { offset: 0, version: "" };

/** 浏览与安装：跨市场检索 + 直接来源安装 */
export function BrowseSection({ onViewMarkets }: { onViewMarkets: () => void }) {
  const { t } = useTranslation("plugins");
  const queryClient = useQueryClient();
  const [selection, setSelection] = useState<string | null>(null);
  const [{ offset, version }, setPage] = useState(firstPage);
  const [showSource, setShowSource] = useState(false);
  const [selected, setSelected] = useState<MarketplacePluginEntry | null>(null);
  const markets = useQuery({
    queryKey: ["plugins-marketplaces"], queryFn: () => pluginsApi.listMarketplaces().then((r) => r.data), throwOnError: false,
  });
  const [query, setQuery] = useState("");
  const keyword = useDeferredValue(query.trim());
  const [source, setSource] = useState("");
  const [ref, setRef] = useState("");
  const [subdir, setSubdir] = useState("");
  const { busy, run } = usePluginAction();

  const marketCheck = useInspection({ name: selected?.name ?? "", marketplace: selected?.marketplace ?? "" },
    !!selected && !selected.installed && selected.installation !== "NOT_AVAILABLE");
  const sourceCheck = useInspection({ source: source.trim(), ref: ref.trim(), subdir: subdir.trim() }, false);

  const active = markets.data?.filter((market) => market.enabled !== false) ?? [];
  const hasMarkets = active.length > 0;
  const marketplace = selection === "" || active.some((market) => market.name === selection)
    ? selection ?? "" : active[0]?.name ?? "";
  const pageSize = 36;
  const search = useQuery({
    enabled: hasMarkets,
    queryKey: ["plugins-search", keyword, marketplace, offset, version],
    queryFn: ({ signal }) => pluginsApi.search(keyword, marketplace, offset, pageSize, signal, version).then((r) => r.data),
    retry: false,
    throwOnError: false,
  });

  const result = hasMarkets ? search.data : undefined;
  const unavailable = Object.keys(result?.errors ?? {});
  const restart = result?.restart_required || unavailable.length > 0;
  const goTo = (next: number) => setPage(next > 0 && result ? { offset: next, version: result.catalog_version } : firstPage);
  const reloadFirst = () => {
    if (!offset) return void search.refetch();
    void queryClient.invalidateQueries({ queryKey: ["plugins-search", keyword, marketplace, 0] });
    setPage(firstPage);
  };

  const retry = async () => {
    if (markets.error) {
      await markets.refetch();
    } else if (hasMarkets) {
      if (marketplace && search.error) {
        await run("refresh", () => pluginsApi.refreshMarketplaces(marketplace).then(() => undefined));
      }
      await search.refetch();
    }
  };

  const onInstall = async (entry: MarketplacePluginEntry) => {
    await run(`install:${entry.marketplace}:${entry.name}`, async () => {
      await pluginsApi.install(entry.name, entry.marketplace, marketCheck.data?.status === "verified" ? marketCheck.data.revision : "");
      setSelected(null);
      toast.success(t("installDone", { name: entry.name }));
      await refreshPluginViews(queryClient);
    });
  };

  const onInstallFromSource = async () => {
    if (!source.trim()) return;
    await run("install-source", async () => {
      const { data } = await pluginsApi.installFromSource(source.trim(), ref.trim(), subdir.trim(),
        sourceCheck.data?.status === "verified" ? sourceCheck.data.revision : "");
      toast.success(t("installDone", { name: data.name }));
      setShowSource(false);
      setSource("");
      setRef("");
      setSubdir("");
      await refreshPluginViews(queryClient);
    });
  };

  return (
    <Card title={t("browse")} actions={<Button variant="primary" onClick={() => setShowSource(true)}>
      <Download size={15} />{t("installFromSource")}</Button>}>
      {hasMarkets && <div className="mb-4 grid gap-2 sm:grid-cols-[minmax(10rem,14rem)_1fr]">
        <Select aria-label={t("marketplaces")} value={marketplace} onChange={(e) => { setSelection(e.target.value); setPage(firstPage); }}>
          {active.map((market) => <option key={market.name} value={market.name}>{market.name}</option>)}
          <option value="">{t("allMarkets")}</option>
        </Select>
        <Input value={query} onChange={(e) => { setQuery(e.target.value); setPage(firstPage); }} aria-label={t("search")} placeholder={t("searchPlaceholder")} />
      </div>}
      <AsyncState pending={markets.isPending || (hasMarkets && search.isPending)} error={markets.error || (hasMarkets && search.error)}
        retry={() => void retry()}>
        {restart && <div role="status" className="mb-3 flex flex-wrap items-center justify-between gap-2 text-sm text-muted">
          <span>{unavailable.length ? t("partialSources", { names: unavailable.join(", ") }) : t("catalogChanged")}</span>
          <Button size="sm" loading={search.isFetching} onClick={reloadFirst}>{t("reloadFirst")}</Button>
        </div>}
        {!hasMarkets ? <EmptyState icon={Store} title={t(markets.data?.length ? "noActiveSources" : "noMarketplaces")}
          action={<Button onClick={onViewMarkets}>{t("viewMarkets")}</Button>} /> :
          !result?.plugins.length ? (restart ? null : <EmptyState icon={SearchX} title={t("noResults")} />) :
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {result.plugins.map((entry) => <PluginCard key={`${entry.marketplace}:${entry.name}`}
              title={entry.name} description={entry.description} meta={[entry.marketplace, entry.category].filter(Boolean).join(" · ")}
              status={entry.installed && <Badge variant="ok">{t("installedBadge")}</Badge>} onOpen={() => setSelected(entry)} />)}
          </div>}
        {result && !restart && (offset > 0 || result.next_offset != null) && <nav className="mt-4 flex flex-wrap items-center justify-end gap-2" aria-label={t("pagination")}>
          {result.plugins.length > 0 && <span className="mr-auto text-xs text-muted">
            {t("range", { start: offset + 1, end: offset + result.plugins.length, total: result.count })}</span>}
          <Button size="sm" disabled={!offset} onClick={() => goTo(offset - pageSize)}>{t("prev")}</Button>
          <Button size="sm" disabled={result.next_offset == null} onClick={() => goTo(result.next_offset ?? offset)}>{t("next")}</Button>
        </nav>}
      </AsyncState>
      <Modal open={!!selected} onClose={() => setSelected(null)} dismissible={!busy} title={selected?.name} placement="right"
        footer={selected && <Button variant="primary" loading={!!busy} disabled={marketCheck.isFetching || marketCheck.data?.status === "invalid" || selected.installed || selected.installation === "NOT_AVAILABLE"}
          onClick={() => onInstall(selected)}>{t(selected.installed ? "installedBadge" : selected.installation === "NOT_AVAILABLE" ? "unavailable" : "install")}</Button>}>
        {selected && <div className="space-y-4 text-sm">
          <Badge variant="neutral">{selected.marketplace}</Badge>
          {markets.data?.find((m) => m.name === selected.marketplace)?.source_type === "github-topic" && <p className="text-xs text-muted">{t("mdTopicHint")}</p>}
          {selected.description && <p>{selected.description}</p>}
          <p className="break-all text-muted">{[selected.url || selected.path, selected.subdir, selected.ref].filter(Boolean).join(" · ")}</p>
          {!selected.installed && selected.installation !== "NOT_AVAILABLE" && <Inspection query={marketCheck} disabled={!!busy} />}
        </div>}
      </Modal>
      <Modal open={showSource} onClose={() => setShowSource(false)} dismissible={!busy} title={t("installFromSource")}>
        <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); void onInstallFromSource(); }}>
          <p className="text-xs leading-relaxed text-muted">{t("sourceHint")}{" "}
            <a className="text-accent underline" href="https://github.com/topics/dsh-plugin" target="_blank" rel="noreferrer">{t("dshDirectory")}</a>
          </p>
          <label className="block space-y-1">
            <span className="text-sm font-medium">{t("sourceLabel")}</span>
            <Input
              value={source}
              onChange={(e) => setSource(e.target.value)}
              placeholder={t("sourcePlaceholder")}
              required aria-label={t("sourceLabel")}
            />
          </label>
          <label className="block space-y-1">
            <span className="text-sm font-medium">{t("refLabel")}</span>
            <Input
              value={ref}
              onChange={(e) => setRef(e.target.value)}
              placeholder={t("refLabel")}
              aria-label={t("refLabel")}
            />
          </label>
          <label className="block space-y-1">
            <span className="text-sm font-medium">{t("subdirLabel")}</span>
            <Input
              value={subdir}
              onChange={(e) => setSubdir(e.target.value)}
              placeholder={t("subdirPlaceholder")}
              aria-label={t("subdirLabel")}
            />
          </label>
          <Inspection query={sourceCheck} disabled={!source.trim() || !!busy} />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <NetworkConfigLink />
            <Button type="submit" variant="primary" loading={!!busy} disabled={!source.trim() || sourceCheck.isFetching || sourceCheck.data?.status === "invalid"}><Download size={14} />{t("install")}</Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}
