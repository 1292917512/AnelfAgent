import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { WandSparkles } from "lucide-react";
import { modelsApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import { useRefreshModels } from "@/lib/model-queries";
import type { ModelConfig } from "@/lib/types";
import { Button } from "@/components/ui";

/** 每个模型的验证独立落盘，最多同时验证三个模型，单个失败不阻断其他模型。 */
export function ProviderThinking({ providerId, models }: { providerId: string; models: ModelConfig[] }) {
  const { t } = useTranslation("models");
  const refresh = useRefreshModels();
  const [done, setDone] = useState(0);
  const candidates = models.filter((model) => model.enabled && model.model_types.includes("chat")
    && !Object.keys(model.thinking ?? {}).length);
  const batch = useMutation({
    mutationKey: ["providerThinking", providerId],
    retry: false,
    mutationFn: async (ids: string[]) => {
      setDone(0);
      const queue = ids.values();
      const failed: string[] = [];
      const worker = async () => {
        for (const id of queue) {
          try {
            await modelsApi.generateThinking(id, { provider_id: providerId });
          } catch (error) {
            failed.push(`${id} · ${apiErrorMessage(error, t("effortTestFailed"))}`);
          }
          setDone((count) => count + 1);
        }
      };
      await Promise.all(Array.from({ length: Math.min(3, ids.length) }, worker));
      return { passed: ids.length - failed.length, failed };
    },
    onSuccess: refresh,
  });
  return <div className="flex flex-wrap items-center gap-2">
    {batch.data && <div role="status" className="max-w-sm break-words text-xs text-muted">
      {t("effortBatchResult", { count: batch.data.passed })}
      {!!batch.data.failed.length && <details className="text-warn">
        <summary className="cursor-pointer">{t("effortBatchFailed", { count: batch.data.failed.length })}</summary>
        {batch.data.failed.map((reason) => <p key={reason}>{reason}</p>)}
      </details>}
    </div>}
    <Button size="sm" disabled={!candidates.length} loading={batch.isPending} title={t("effortBatchHint")}
      onClick={() => batch.mutate(candidates.map((model) => model.id))}>
      {!batch.isPending && <WandSparkles size={14} />}
      {batch.isPending ? t("effortBatchProgress", { done, count: batch.variables.length })
        : t("effortBatch", { count: candidates.length })}
    </Button>
  </div>;
}
