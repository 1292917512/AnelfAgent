import { lazy, Suspense, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Plus, RefreshCw, Server, Trash2 } from "lucide-react";
import { modelsApi, providersApi } from "@/lib/api";
import type { ProviderConfig } from "@/lib/types";
import { ListToolbar } from "@/components/common/ListToolbar";
import { ResourceCard, ResourceDetail, PagedResourceGrid } from "@/components/common/ResourceDirectory";
import { useDetailSelection } from "@/hooks/useDetailSelection";
import { Button, EmptyState, ConfirmDialog, toast } from "@/components/ui";
import { AsyncState, PageSkeleton, QueryError } from "@/components/common/AsyncState";
const ProviderForm = lazy(() => import("./config/ProviderForm").then(m => ({ default: m.ProviderForm })));
const ProviderDetail = lazy(() => import("./config/ProviderDetail").then(m => ({ default: m.ProviderDetail })));

/** 模型配置面板：供应商目录与配置详情 */
export function ConfigPanel() {
  const { t } = useTranslation("models");
  const qc = useQueryClient();
  const detail = useDetailSelection("provider");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [showNewProvider, setShowNewProvider] = useState(false);
  const [deleting, setDeleting] = useState<ProviderConfig | null>(null);

  const { data: providers = [], isPending, error, refetch } = useQuery<ProviderConfig[]>({
    queryKey: ["providers"],
    queryFn: ({ signal }) => providersApi.list(signal).then(r => r.data), throwOnError: false,
  });

  const removeProviderMut = useMutation({
    mutationFn: (pid: string) => providersApi.remove(pid),
    onSuccess: (response, pid) => {
      if (response?.data?.revoked === false) toast.info(t("account.revokeUnknown"));
      for (const key of ["providerAccount", "remoteModels", "providerModels"]) qc.removeQueries({ queryKey: [key, pid] });
      for (const key of ["providers", "priorities", "subAgents"]) void qc.invalidateQueries({ queryKey: [key] });
      if (detail.selected) detail.close();
      setDeleting(null);
    },
  });

  const reloadMut = useMutation({
    mutationFn: () => modelsApi.reload().then((r) => r.data),
    onSuccess: (summary) => {
      qc.invalidateQueries({ queryKey: ["providers"] });
      qc.invalidateQueries({ queryKey: ["priorities"] });
      qc.invalidateQueries({ queryKey: ["providerModels"] });
      const pa = summary.providers.added.length, pr = summary.providers.removed.length, pc = summary.providers.changed.length;
      const ma = summary.models.added.length, mr = summary.models.removed.length, mc = summary.models.changed.length;
      if (pa + pr + pc + ma + mr + mc === 0) {
        toast.info(t("reloadNoChange"));
      } else {
        toast.success(t("reloadResult", { pa, pr, pc, ma, mr, mc }));
      }
    },

  });

  const provider = providers.find(p => p.id === detail.selected);
  const keyword = search.trim().toLowerCase();
  const matches = providers.filter(p => [p.name, p.id, p.api_type].join(" ").toLowerCase().includes(keyword));
  return <div className="space-y-4">
    <AsyncState pending={isPending} error={error} retry={() => void refetch()}>
      {detail.selected ? <ResourceDetail key={detail.selected} title={provider?.name || detail.selected} meta={provider?.base_url}
        backLabel={t("providersAndModels")} onBack={detail.close}>
        {provider ? <ProviderDetail provider={provider} /> : <EmptyState title={t("common:noMatches")} />}
      </ResourceDetail> : <>
        <ListToolbar search={search} onSearch={value => { setSearch(value); setPage(1); }} count={matches.length}>
          <Button size="sm" variant="ghost" loading={reloadMut.isPending} onClick={() => reloadMut.mutate()} title={t("reloadFromDiskHint")}>
            <RefreshCw size={15} />{t("reloadFromDisk")}</Button>
          <Button size="sm" variant="primary" onClick={() => setShowNewProvider(true)}><Plus size={15} />{t("addProvider")}</Button>
        </ListToolbar>
        <PagedResourceGrid items={matches} page={page} onPage={setPage}>{p => <ResourceCard key={p.id} id={p.id} title={p.name || p.id}
          description={p.account ? p.account.title + " · " + t(p.account_enabled ? "account.enabled" : "account.off")
            : p.provider_enabled === false ? p.api_type + " · " + t("account.off") : p.api_type}
          icon={Server} onOpen={() => detail.open(p.id)} meta={t("nModels", { count: p.model_count })}
          actions={<Button size="icon" variant="ghost" title={t("deleteProvider")} onClick={() => setDeleting(p)}><Trash2 size={14} /></Button>} />}</PagedResourceGrid>
        {!matches.length && <EmptyState icon={Server} title={t(keyword ? "common:noMatches" : "noProviders")}
          description={!keyword && t("firstProviderHint")} />}
      </>}
    </AsyncState>
    {showNewProvider && <Suspense fallback={<PageSkeleton />}><ProviderForm onClose={() => setShowNewProvider(false)} onAccountCreated={detail.open} /></Suspense>}
    <ConfirmDialog open={!!deleting} title={t("deleteProvider")} message={<>{t("confirmDeleteProvider", { name: deleting?.name || deleting?.id, count: deleting?.model_count ?? 0 })}
      {removeProviderMut.isError && <QueryError compact error={removeProviderMut.error} />}</>}
      onClose={() => setDeleting(null)} onConfirm={() => { if (deleting) removeProviderMut.mutate(deleting.id); }} danger loading={removeProviderMut.isPending} />
  </div>;
}
