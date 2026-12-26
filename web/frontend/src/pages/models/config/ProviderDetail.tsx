import { lazy, Suspense, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Download, ListOrdered, Plus } from "lucide-react";
import { providersApi, modelsApi } from "@/lib/api";
import { useRefreshModels } from "@/lib/model-queries";
import type {
  CreateModelConfig,
  ModelConfig,
  ProviderConfig,
  UpdateModelConfig,
} from "@/lib/types";
import { PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { ListToolbar } from "@/components/common/ListToolbar";
import { cn } from "@/lib/utils";
import { Button, ConfirmDialog, toast } from "@/components/ui";
import { ModelCard } from "./ModelCard";
import { ProviderThinking } from "./ProviderThinking";
import { ProviderConfigEditor } from "./ProviderConfigEditor";
import { AccountConnection, useConnection } from "./AccountConnection";

const ModelEditorDialog = lazy(() => import("./ModelEditorDialog").then(m => ({ default: m.ModelEditorDialog })));
const ManualAddForm = lazy(() => import("./ManualAddForm").then(m => ({ default: m.ManualAddForm })));
const RemoteModelPicker = lazy(() => import("./RemoteModelPicker").then(m => ({ default: m.RemoteModelPicker })));
const ModelNameDialog = lazy(() => import("./ModelNameDialog"));
const ModelOrderDialog = lazy(() => import("./ModelOrderDialog"));

/** Provider configuration, model discovery and model operations. */
export function ProviderDetail({ provider }: { provider: ProviderConfig }) {
  const { t } = useTranslation(["models", "common"]);
  const qc = useQueryClient();
  const pid = provider.id;
  const connection = useConnection(provider);
  const canBrowse = !provider.account || (connection.query.data?.authorized && !connection.query.data.pending);
  const [search, setSearch] = useState("");

  const [testResult, setTestResult] = useState("");
  const [resultModelId, setResultModelId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<ModelConfig | null>(null);
  const operation = useRef(false);
  const [expandedModel, setExpandedModel] = useState<string | null>(null);
  const [editorId, setEditorId] = useState<string | null>(null);
  const [pendingModelId, setPendingModelId] = useState<string | null>(null);
  const [showManualAdd, setShowManualAdd] = useState(false);
  const [showRemote, setShowRemote] = useState(false);
  const [naming, setNaming] = useState<{ model: ModelConfig; action: "copy" | "rename" } | null>(null);
  const [sorting, setSorting] = useState(false);
  const [addingRemote, setAddingRemote] = useState(false);

  const { data: providerModels = [], isPending, error, refetch } = useQuery<ModelConfig[]>({
    queryKey: ["providerModels", pid],
    queryFn: ({ signal }) => providersApi.models(pid, signal).then(r => r.data), throwOnError: false,
  });

  const editorModel = providerModels.find((item) => item.id === editorId);
  const refreshModels = useRefreshModels();
  const invalidateModels = () => Promise.all([refreshModels(), qc.invalidateQueries({ queryKey: ["providers"] })]);

  const addModelMut = useMutation({
    mutationFn: (data: CreateModelConfig) => providersApi.createModel(pid, data),
    onSuccess: () => {
      invalidateModels();
      qc.invalidateQueries({ queryKey: ["remoteModels", pid] });
    },
  });
  const updateModelMut = useMutation({
    mutationFn: ({ mid, data }: { mid: string; data: UpdateModelConfig }) =>
      modelsApi.update(mid, data, providerModels.find(item => item.id === mid)?.config_revision),
    onSettled: invalidateModels,
  });
  const removeModelMut = useMutation({
    mutationFn: (mid: string) => modelsApi.remove(mid),
    onSuccess: () => { invalidateModels(); setExpandedModel(null); setDeleting(null); },
  });

  const handleProbe = async (m: ModelConfig) => {
    if (operation.current) return;
    operation.current = true;
    setPendingModelId(m.id);
    setResultModelId(m.id);
    setTestResult("");
    try {
      const r = await modelsApi.probe(provider.base_url, provider.api_key, m.model, provider.api_type, pid);
      const d = r.data;
      if (!d.error) {
        const patch: UpdateModelConfig = {
          supports_vision: d.supports_vision ?? false,
          supports_tools: d.supports_tools ?? false,
        };
        if (d.vision_format) patch.vision_format = d.vision_format;
        await updateModelMut.mutateAsync({ mid: m.id, data: patch });
        setTestResult(t("probeDone") + ": " + JSON.stringify(d));
      } else { setTestResult(t("probeFailed") + ": " + String(d.error)); }
    } catch { setTestResult(t("probeError")); }
    setPendingModelId(null);
    operation.current = false;
  };

  const handleAutoConfig = async (m: ModelConfig) => {
    if (operation.current) return;
    operation.current = true;
    setPendingModelId(m.id);
    setResultModelId(m.id);
    setTestResult(t("autoConfigLoading"));
    try {
      const r = await providersApi.modelInfo(m.model, provider.api_type);
      const info = r.data;
      if (!info.found) {
        setTestResult(t("autoConfigNotFound"));
        return;
      }
      const patch: UpdateModelConfig = {};
      if (info.max_input_tokens) patch.context_window = info.max_input_tokens;
      if (info.supports_vision !== undefined) patch.supports_vision = info.supports_vision;
      if (info.supports_tools !== undefined) patch.supports_tools = info.supports_tools;
      await updateModelMut.mutateAsync({ mid: m.id, data: patch });
      const parts: string[] = [];
      if (info.max_input_tokens) parts.push(`context=${info.max_input_tokens}`);
      if (info.supports_vision) parts.push("vision=true");
      if (info.supports_tools) parts.push("tools=true");
      if (info.input_cost_per_token != null) parts.push(`input=$${(info.input_cost_per_token * 1e6).toFixed(2)}/M`);
      if (info.output_cost_per_token != null) parts.push(`output=$${(info.output_cost_per_token * 1e6).toFixed(2)}/M`);
      setTestResult(t("autoConfigDone") + ": " + parts.join(", "));
    } catch {
      setTestResult(t("autoConfigError"));
    } finally {
      operation.current = false;
      setPendingModelId(null);
    }
  };

  const needle = search.trim().toLowerCase();
  const visibleModels = providerModels.filter(m => [m.name, m.id, m.model, ...m.model_types].join(" ").toLowerCase().includes(needle));
  return (
    <div className="rounded-xl border border-border bg-card p-3 md:p-4 space-y-4">
      {provider.account && <AccountConnection provider={provider} connection={connection} />}
      <ProviderConfigEditor provider={provider} />

      {/* 模型列表操作 */}
      <div className="flex items-center justify-between flex-wrap gap-2">
        <p className="text-xs font-semibold text-muted uppercase tracking-wider">{t("modelList")}</p>
        <div className="flex flex-wrap gap-2">
          {!provider.account && <ProviderThinking key={pid} providerId={pid} models={providerModels} />}
          {providerModels.length > 1 && <Button variant="secondary" size="sm" onClick={() => setSorting(true)}>
            <ListOrdered size={14} /> {t("reorderModels")}
          </Button>}
          {!provider.account && <Button
            variant="secondary" size="sm"
            onClick={() => { setShowManualAdd(!showManualAdd); setShowRemote(false); }}
            className={cn(showManualAdd && "border-accent text-accent bg-accent-subtle")}
          >
            <Plus size={12} /> {t("manualAdd")}
          </Button>}
          <Button
            variant={provider.account && canBrowse ? "primary" : "secondary"} size="sm" disabled={!canBrowse}
            onClick={() => { setShowRemote(!showRemote); setShowManualAdd(false); }}
            className={cn(showRemote && "border-accent text-accent bg-accent-subtle")}
          >
            <Download size={12} /> {t("browseRemote")}
          </Button>
        </div>
      </div>

      {showManualAdd && (<Suspense fallback={<PageSkeleton />}><ManualAddForm
          onSubmit={async (data) => { await addModelMut.mutateAsync(data); }}
          onCancel={() => setShowManualAdd(false)}
          isPending={addModelMut.isPending}
        /></Suspense>)}

      {showRemote && canBrowse && (<Suspense fallback={<PageSkeleton />}><RemoteModelPicker
          managed={!!provider.account}
          providerId={pid}
          apiType={provider.api_type}
          existingModels={providerModels}
          onAdd={async (data) => { await addModelMut.mutateAsync(data); }}
          isAdding={addingRemote}
          onAddingChange={setAddingRemote}
        /></Suspense>)}

      <ListToolbar search={search} onSearch={setSearch} count={isPending ? undefined : visibleModels.length} />
      {isPending && <PageSkeleton />}
      {error && <QueryError compact error={error} retry={() => void refetch()} />}
      <div className="space-y-2">
        {visibleModels.map((m) => (
          <ModelCard
            key={m.id}
            accountEnabled={provider.account_enabled}
            providerEnabled={provider.provider_enabled !== false}
            onEnable={enabled => updateModelMut.mutate({ mid: m.id, data: { enabled } })}
            model={m}
            expanded={expandedModel === m.id}
            onToggle={() => { setExpandedModel(expandedModel === m.id ? null : m.id); setTestResult(""); }}
            onEdit={() => setEditorId(m.id)}
            onCopy={() => setNaming({ model: m, action: "copy" })}
            onRename={() => setNaming({ model: m, action: "rename" })}
            onProbe={() => handleProbe(m)}
            onAutoConfig={() => handleAutoConfig(m)}
            onRemove={() => setDeleting(m)}
            testResult={resultModelId === m.id ? testResult : ""}
            isPending={pendingModelId === m.id}
            disabled={pendingModelId !== null || updateModelMut.isPending}
          />
        ))}
        {!isPending && !error && visibleModels.length === 0 && <p className="text-sm text-muted py-4 text-center">{t(search ? "common:noMatches" : "noModels")}</p>}
      </div>

      <ConfirmDialog open={!!deleting} title={t("deleteModel")} message={t("confirmDeleteModel", { name: deleting?.id })}
        onClose={() => setDeleting(null)} onConfirm={() => { if (deleting) removeModelMut.mutate(deleting.id); }} danger loading={removeModelMut.isPending} />
      {naming && <Suspense><ModelNameDialog providerId={pid} source={naming.model} action={naming.action} models={providerModels}
        onClose={() => setNaming(null)} onSaved={(id, remote) => {
          if (![id, remote, ...naming.model.model_types].join(" ").toLowerCase().includes(needle)) setSearch("");
          setExpandedModel(id);
          invalidateModels();
          void qc.invalidateQueries({ queryKey: ["remoteModels", pid] });
          if (naming.action === "rename") void qc.invalidateQueries({ queryKey: ["subAgents"] });
          toast.success(t(naming.action === "copy" ? "copyCreated" : "modelRenamed", { name: id }));
        }} /></Suspense>}
      {sorting && <Suspense><ModelOrderDialog models={providerModels} providerId={pid} onClose={() => setSorting(false)}
        reload={async () => (await refetch({ throwOnError: true })).data ?? []} /></Suspense>}
      {editorModel && (<Suspense fallback={<PageSkeleton />}><ModelEditorDialog
          provider={provider}
          model={editorModel}
          onClose={() => setEditorId(null)}
        /></Suspense>)}
    </div>
  );
}
