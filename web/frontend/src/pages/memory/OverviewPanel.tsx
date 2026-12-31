import { Fragment, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { memoryApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import { Card } from "@/components/common/Card";
import { MemoryDistribution } from "./MemoryDistribution";
import { StatCard } from "@/components/common/StatCard";
import { Link } from "react-router-dom";
import { Trash2, RefreshCw, AlertTriangle, MessagesSquare, LibraryBig, NotebookPen, ChevronRight } from "lucide-react";
import { Button, ConfirmDialog } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";

type VectorIndex = "memory" | "conversations";
type ReuseRequest = { index: VectorIndex; revision: string; model: string };

export function OverviewPanel() {
  const { t } = useTranslation("memory");
  const queryClient = useQueryClient();
  const [confirmation, setConfirmation] = useState<"vectors" | "index" | VectorIndex | ReuseRequest | null>(null);
  const reuse = typeof confirmation === "object" ? confirmation : null;
  const selectedIndex = confirmation === "memory" || confirmation === "conversations" ? confirmation : null;
  const healthQuery = useQuery({
    queryKey: ["memoryHealth"],
    queryFn: async ({ signal }) => {
      const { data } = await memoryApi.health(signal);
      if ("error" in data) throw new Error(data.error);
      return data;
    },
    throwOnError: false,
    refetchInterval: 10000,
  });
  const indexQuery = useQuery({
    queryKey: ["indexStatus"], throwOnError: false,
    queryFn: async ({ signal }) => {
      const { data } = await memoryApi.index.status(signal);
      if ("error" in data) throw new Error(String(data.error));
      return data;
    },
  });
  const health = healthQuery.data;
  const indexStatus = indexQuery.data;
  const resyncMutation = useMutation({
    mutationFn: async (force: boolean) => {
      const { data } = await memoryApi.index.resync(force);
      if ("error" in data) throw new Error(data.error);
      return data;
    },
    onSuccess: () => Promise.all(["indexStatus", "memoryDocs", "memoryHealth"].map(key =>
      queryClient.invalidateQueries({ queryKey: [key] }))),
  });
  const cleanCacheMutation = useMutation({ mutationFn: () => memoryApi.index.cleanCache(), onSuccess: () => queryClient.invalidateQueries({ queryKey: ["indexStatus"] }) });
  const retryCogneeMutation = useMutation({
    mutationFn: () => memoryApi.cognee.retry(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["memoryHealth"] }),
  });
  const refreshVectors = () => Promise.all(["memoryHealth", "indexStatus"].map(key =>
    queryClient.invalidateQueries({ queryKey: [key] })));
  const rebuildVectorsMutation = useMutation({
    mutationFn: (index: VectorIndex | null) => index ? memoryApi.index.recoverVectors(index) : memoryApi.index.rebuildVectors(),
    onSettled: refreshVectors,
  });
  const reuseVectors = useMutation({
    mutationFn: ({ index, revision }: ReuseRequest) => memoryApi.index.reuseVectors(index, revision),
    onSettled: refreshVectors,
  });
  const vectorsBusy = rebuildVectorsMutation.isPending || reuseVectors.isPending;

  const indexes = health?.embedding_indexes;
  const affected = (["memory", "conversations"] as const).filter((key) =>
    indexes?.[key]?.state === "unverified" || indexes?.[key]?.state === "incompatible");
  const warnings = [...(health?.warnings ?? [])];
  for (const key of affected) {
    const reason = indexes?.[key]?.state === "unverified" ? "unverified" : "incompatible";
    warnings.push(t(`vectorIndex.${reason}`, { index: t(`vectorIndex.${key}`) }));
  }
  const pendingVectors = health?.embedding_pending?.total;
  const vectorProgress = () => {
    if (affected.length) return { value: t("vectorIndex.paused"), variant: "warn" } as const;
    if (pendingVectors == null || (!pendingVectors && health?.embedding_available === false)) {
      return { value: t("common:unavailable") } as const;
    }
    if (!pendingVectors) return { value: t("pendingVectorsSynced"), variant: "ok" } as const;
    return {
      value: t("pendingVectorsCount", { count: pendingVectors }),
      variant: health?.embedding_available ? "default" : "warn",
    } as const;
  };
  const domains = health?.embedding_domains || {};
  const domainValue = (d?: { model?: string; dims?: number | null }) =>
    d?.model ? `${d.model}${d.dims ? ` (${t("dimsValue", { dims: d.dims })})` : ""}` : t("common:unavailable");
  const cognee = health?.cognee;
  const cogneeAvailability = cognee?.availability;
  const cogneeSync = cognee?.sync;

  return (
    <div className="space-y-4">
      <nav aria-label={t("archive.browse")} className="grid gap-2 md:grid-cols-3 md:gap-3">
        {([
          { tab: "conv", Icon: MessagesSquare, color: "bg-accent-subtle text-accent" },
          { tab: "ltm", Icon: LibraryBig, color: "bg-accent2-subtle text-accent2" },
          { tab: "daily", Icon: NotebookPen, color: "bg-ok-subtle text-ok" },
        ] as const).map(({ tab, Icon, color }) => (
          <Link key={tab} to={`?tab=${tab}`} className="group flex min-w-0 items-center gap-3 rounded-xl border border-border bg-card px-3 py-2 shadow-sm md:p-4 transition-colors hover:border-accent/60 hover:bg-elevated">
            <span className={`grid size-9 shrink-0 place-items-center rounded-xl md:size-11 ${color}`}><Icon size={21} /></span>
            <div className="min-w-0 flex-1"><span className="font-semibold text-heading">{t(`tabs.${tab}`)}</span>
              <p className="text-xs leading-relaxed md:mt-1 text-muted">{t(`archive.shortcuts.${tab}`)}</p></div>
            <ChevronRight size={16} className="shrink-0 text-muted group-hover:text-accent" />
          </Link>
        ))}
      </nav>
      {!health ? (
        <Card title={t("healthTitle")}>{healthQuery.isError
          ? <QueryError compact error={healthQuery.error} retry={() => void healthQuery.refetch()} />
          : <p className="text-sm text-muted">{t("common:loading")}</p>}</Card>
      ) : (
        <Card title={t("healthSubtitle")} subtitle={t("totalMemories", { count: health.total_memories || 0 })} actions={
          <Button size="sm" onClick={() => setConfirmation("vectors")} disabled={vectorsBusy} className="text-danger">
            <RefreshCw size={14} /> {t("rebuildVectors")}
          </Button>
        }>
          <MemoryDistribution counts={health.type_counts ?? {}} threshold={health.warn_threshold || 200} />
          {warnings.length > 0 && (
            <div className="space-y-2 mb-4">
              {warnings.map((w) => (
                <div key={w} className="flex items-start gap-2 p-3 rounded-md bg-warn-subtle border border-[var(--warn)] text-sm">
                  <AlertTriangle size={16} className="flex-shrink-0 mt-0.5 text-warn" />
                  <span className="text-foreground">{w}</span>
                </div>
              ))}
            </div>
          )}
          {affected.length > 0 && (
            <div className="flex flex-wrap gap-2 mb-4">
              {affected.map(key => {
                const revision = indexes?.[key]?.reuse_revision;
                const model = domains.text?.model;
                const index = t(`vectorIndex.${key}`);
                return <Fragment key={key}>
                  {revision && model && <Button size="sm" disabled={vectorsBusy}
                    onClick={() => setConfirmation({ index: key, revision, model })}>
                    {t("vectorIndex.reuse", { index })}
                  </Button>}
                  <Button size="sm" variant="secondary" onClick={() => setConfirmation(key)}
                    disabled={!health.embedding_available || vectorsBusy}>
                    <RefreshCw size={14} /> {t("vectorIndex.recover", { index })}
                  </Button>
                </Fragment>;
              })}
            </div>
          )}
          {reuseVectors.isError && <p role="alert" className="mb-3 text-sm text-danger">
            {apiErrorMessage(reuseVectors.error, t("vectorIndex.reuseFailed"))}
          </p>}
          {reuseVectors.isSuccess && indexes?.[reuseVectors.variables.index]?.state === "ready" &&
            <p role="status" className="mb-3 text-sm text-ok">{t("vectorIndex.reused", {
              index: t(`vectorIndex.${reuseVectors.variables.index}`), dims: reuseVectors.data.data.dims,
            })}</p>}
          <div className="grid grid-cols-2 gap-4 md:grid-cols-3">
            <StatCard compact label={t("embeddingText")} value={domainValue(domains.text)}
              variant={domains.text?.available ? "ok" : domains.text?.model ? "warn" : "default"} />
            <StatCard compact label={t("embeddingVision")} value={domainValue(domains.vision)}
              variant={domains.vision?.available ? "ok" : domains.vision?.model ? "warn" : "default"} />
            <StatCard compact label={t("ftsSearch")} value={health.fts_available ? t("common:available") : t("common:unavailable")}
              variant={health.fts_available ? "ok" : "default"} />
            <StatCard compact label={t("fileIndex")} value={t("filesChunks", { files: health.files || 0, chunks: health.chunks || 0 })} />
            <StatCard compact label={t("cache")} value={t("cacheEntries", { count: health.embedding_cache || 0 })} />
            <StatCard compact label={t("pendingVectors")} {...vectorProgress()} />
          </div>
        </Card>
      )}

      {cognee && <Card title={t("cogneeStatus")} subtitle={cogneeAvailability?.reason || t("cogneeStatusSubtitle")} actions={
        (cogneeSync?.failed ?? 0) > 0 ? (
          <Button size="sm" onClick={() => retryCogneeMutation.mutate()} disabled={retryCogneeMutation.isPending}>
            <RefreshCw size={14} /> {t("retryFailedSync")}
          </Button>
        ) : undefined
      }>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <StatCard compact label={t("cogneeInstalled")} value={cogneeAvailability?.installed ? (cogneeAvailability.version || t("common:available")) : t("common:unavailable")}
            variant={cogneeAvailability?.installed ? "ok" : "default"} />
          <StatCard compact label={t("cogneeReady")} value={cogneeAvailability?.ready ? t("common:available") : t("common:unavailable")}
            variant={cogneeAvailability?.ready ? "ok" : "default"} />
          <StatCard compact label={t("syncPending")} value={String(cogneeSync?.pending || 0)} />
          <StatCard compact label={t("syncFailed")} value={String(cogneeSync?.failed || 0)}
            variant={(cogneeSync?.failed || 0) > 0 ? "danger" : "default"} />
        </div>
      </Card>}

      <Card title={t("fileIndexTitle")} subtitle={t("fileIndexSubtitle")} actions={
        <div className="flex flex-wrap gap-2">
          <Button size="sm" onClick={() => cleanCacheMutation.mutate()} disabled={cleanCacheMutation.isPending}>
            <Trash2 size={14} /> {t("cleanCache")}
          </Button>
          <Button size="sm" onClick={() => resyncMutation.mutate(false)} disabled={resyncMutation.isPending}>
            <RefreshCw size={14} /> {t("incrementalSync")}
          </Button>
          <Button size="sm" onClick={() => setConfirmation("index")} disabled={resyncMutation.isPending} className="text-danger">
            <RefreshCw size={14} /> {t("fullRebuild")}
          </Button>
        </div>
      }>
        {resyncMutation.isPending ? (
          <p role="status" className="text-sm text-muted mb-3">{t("indexSyncPending")}</p>
        ) : resyncMutation.isError ? (
          <p role="alert" className="text-sm text-danger mb-3">{t("indexSyncError")}</p>
        ) : resyncMutation.data ? (
          <p role="status" className={`text-sm mb-3 ${resyncMutation.data.failed ? "text-warn" : "text-muted"}`}>
            {t("indexSyncResult", { ...resyncMutation.data })}
          </p>
        ) : null}
        {indexStatus ? (
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-3">
            {Object.entries(indexStatus).map(([k, v]) => (
              <StatCard compact key={k} label={t(`indexLabels.${k}`, { defaultValue: k })} value={typeof v === "boolean" ? (v ? t("common:available") : t("common:unavailable")) : String(v)}
                variant={typeof v === "boolean" ? (v ? "ok" : "default") : undefined} />
            ))}
          </div>
        ) : indexQuery.isError ? <QueryError compact error={indexQuery.error} retry={() => void indexQuery.refetch()} />
          : <p className="text-sm text-muted">{t("common:loading")}</p>}
      </Card>
      <ConfirmDialog open={confirmation !== null} onClose={() => setConfirmation(null)} danger={!reuse}
        confirmDisabled={!!reuse && (indexes?.[reuse.index]?.reuse_revision !== reuse.revision || domains.text?.model !== reuse.model)}
        title={reuse ? t("vectorIndex.reuse", { index: t(`vectorIndex.${reuse.index}`) })
          : selectedIndex ? t("vectorIndex.recover", { index: t(`vectorIndex.${selectedIndex}`) })
          : t(confirmation === "vectors" ? "rebuildVectors" : "fullRebuild")}
        message={reuse ? t("vectorIndex.reuseConfirm", { index: t(`vectorIndex.${reuse.index}`), model: reuse.model })
          : selectedIndex ? t("vectorIndex.confirm", { index: t(`vectorIndex.${selectedIndex}`) })
          : t(confirmation === "vectors" ? "rebuildVectorsConfirm" : "fullRebuildConfirm")}
        onConfirm={() => {
          if (reuse) reuseVectors.mutate(reuse);
          else if (confirmation === "vectors" || selectedIndex) {
            reuseVectors.reset();
            rebuildVectorsMutation.mutate(selectedIndex);
          } else if (confirmation === "index") resyncMutation.mutate(true);
          setConfirmation(null);
        }} />
    </div>
  );
}
