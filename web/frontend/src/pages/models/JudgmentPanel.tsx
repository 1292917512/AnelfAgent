import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { FlaskConical } from "lucide-react";
import { judgmentApi } from "@/lib/api";
import { configMetaQuery } from "@/lib/config-queries";
import type { JudgmentChannel } from "@/lib/types";
import { Badge, Button, type BadgeVariant } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { ConfigGroupFields } from "@/pages/config/RegisteredConfigPanel";
import { JudgmentTestResultCard } from "./judgment/JudgmentTestResultCard";
import { JudgmentProviders } from "./judgment/JudgmentProviders";

/** 判断能力的统一配置组（与后端 agent/judgment/configs.py 对应） */
const CONFIG_GROUP = "judgment/core";

const CHANNEL_VARIANT: Record<JudgmentChannel, BadgeVariant> = {
  typesafe: "ok",
  llm_fallback: "warn",
  disabled: "neutral",
  unavailable: "danger",
};

/** 服务状态与测速结果绑定当前配置，切换连接后重新获取。 */
function JudgmentConnection({ revision }: { revision: string }) {
  const { t } = useTranslation("models");
  const cache = useQueryClient();
  const statusQuery = useQuery({
    queryKey: ["judgmentStatus", revision],
    queryFn: () => judgmentApi.status().then((r) => r.data),
    throwOnError: false,
  });
  const testMutation = useMutation({
    mutationFn: () => judgmentApi.test().then((r) => r.data),
    onSettled: () => cache.invalidateQueries({ queryKey: ["judgmentCatalog"] }),
  });

  const status = statusQuery.data;
  const native = status?.provider_id && status.model_id ? `${status.provider_id} / ${status.model_id}` : status?.base_url;

  return (
      <div className="rounded-md border border-border bg-card p-4 space-y-3">
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2">
            <span className="text-sm text-heading font-medium">{t("judgment.channelStatus")}</span>
            {status && (
              <Badge variant={CHANNEL_VARIANT[status.channel]}>
                {status.channel === "typesafe" && status.protocol
                  ? t(`judgment.protocols.${status.protocol}`) : t(`judgment.channel.${status.channel}`)}
              </Badge>
            )}
            {status?.api_key_configured && (
              <Badge variant="info">{t("judgment.keyConfigured")}</Badge>
            )}
          </div>
          <Button
            variant="primary"
            size="sm"
            onClick={() => testMutation.mutate()}
            loading={testMutation.isPending}
            disabled={!status || status.channel === "disabled" || status.channel === "unavailable"}
          >
            <FlaskConical size={13} />
            {t("judgment.testChannel")}
          </Button>
        </div>
        <p className="text-xs leading-relaxed text-muted">{t("judgment.testHint")}</p>
        {status?.error && <p role="alert" className="text-sm text-danger">{status.error}</p>}
        {statusQuery.isError && <p role="alert" className="text-sm text-danger">{statusQuery.error.message}</p>}
        {status && !status.error && (
          <div className="text-xs text-muted font-mono break-all">
            {status.channel === "typesafe"
              ? `${native} · ${status.model}`
              : status.channel === "llm_fallback"
                ? status.fallback_model || t("judgment.defaultChain")
                : t(`judgment.channel.${status.channel}`)}
            {` · ${t("judgment.timeout", { seconds: status.timeout })}`}
          </div>
        )}
        {testMutation.data && <JudgmentTestResultCard result={testMutation.data} />}
        {testMutation.isError && (
          <div className="text-xs text-danger">{testMutation.error.message}</div>
        )}
      </div>
  );
}

/** 判断服务连接与策略配置，字段由统一配置元数据驱动。 */
export function JudgmentPanel() {
  const config = useQuery(configMetaQuery);
  const section = config.data?.groups.find((group) => group.group === CONFIG_GROUP);
  const catalog = useQuery({
    queryKey: ["judgmentCatalog"],
    queryFn: () => judgmentApi.catalog().then((r) => r.data),
    refetchInterval: 5000,
    throwOnError: false,
  });
  const revision = `${config.dataUpdatedAt}:${catalog.data?.revision ?? "0"}`;

  return (
    <div className="space-y-4">
      <JudgmentProviders catalog={catalog.data} error={catalog.error} revision={revision} />
      {config.error && <QueryError compact error={config.error} retry={() => void config.refetch()} />}
      {config.data && <JudgmentConnection key={revision} revision={revision} />}
      {section && <ConfigGroupFields {...section} />}
    </div>
  );
}
