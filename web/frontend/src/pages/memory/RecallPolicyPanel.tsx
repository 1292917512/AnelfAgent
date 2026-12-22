import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Check, Brain } from "lucide-react";
import { configMetaQuery, saveConfigField } from "@/lib/config-queries";
import { apiErrorMessage } from "@/lib/api/client";
import { QueryError } from "@/components/common/AsyncState";
import { ConfigSource } from "@/components/common/ConfigSource";
import { Card } from "@/components/common/Card";
import { LoadingBlock, Switch } from "@/components/ui";
import { toast } from "@/stores/toast-store";
import { cn } from "@/lib/utils";
import { Link } from "react-router-dom";
import { ConfigLink } from "@/components/common/ConfigLink";

const LEVELS = ["off", "tags", "fast", "deep"] as const;

export function RecallPolicyPanel() {
  const { t } = useTranslation("settings");
  const client = useQueryClient();
  const query = useQuery(configMetaQuery);
  const items = query.data?.groups.flatMap((group) => group.items) ?? [];
  const level = items.find((item) => item.key === "memory_recall_level");
  const background = items.find((item) => item.key === "memory_recall_background");
  const save = useMutation({
    mutationFn: ({ key, value }: { key: string; value: unknown }) =>
      saveConfigField(client, key, value),
    onSuccess: () => {
      toast.success(t("common:saved"));
    },
    onError: (error) => toast.error(apiErrorMessage(error, t("common:requestFailed"))),
  });
  if (query.isError && !query.data)
    return <QueryError error={query.error} retry={() => void query.refetch()} />;
  if (query.isPending) return <LoadingBlock />;
  return (
    <Card title={t("recallPolicy.title")} subtitle={t("recallPolicy.subtitle")}>
      {query.error && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
      <div
        role="group"
        aria-label={t("recallPolicy.title")}
        className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4"
      >
        {LEVELS.map((value) => (
          <button
            key={value}
            type="button"
            aria-pressed={level?.value === value}
            disabled={save.isPending || !level?.editable}
            onClick={() => {
              if (value !== level?.value) save.mutate({ key: "memory_recall_level", value });
            }}
            className={cn(
              "rounded-xl border p-4 text-left transition-colors disabled:opacity-60",
              level?.value === value
                ? "border-accent/50 bg-accent/10"
                : "border-border bg-elevated/30 hover:border-accent/30",
            )}
          >
            <span className="flex items-center justify-between text-sm font-semibold text-heading">
              {t(`recallPolicy.levels.${value}.title`)}
              {level?.value === value ? (
                <Check size={16} className="text-accent" />
              ) : (
                <Brain size={16} className="text-muted" />
              )}
            </span>
            <span className="mt-3 block text-xs leading-6 text-muted">
              {t(`recallPolicy.levels.${value}.body`)}
            </span>
          </button>
        ))}
      </div>
      {level && <ConfigSource item={level} />}
      <div className="mt-5 flex items-start gap-3 rounded-xl bg-elevated/40 p-4">
        <Switch
          checked={background?.value === true}
          disabled={save.isPending || !background?.editable}
          label={t("recallPolicy.background")}
          onChange={(value) =>
            save.mutate({ key: "memory_recall_background", value })
          }
        />
        <div>
          <p className="text-sm text-heading">{t("recallPolicy.background")}</p>
          <p className="mt-1 text-xs leading-6 text-muted">
            {t("recallPolicy.backgroundHint")}
          </p>
          {background && <ConfigSource item={background} />}
        </div>
      </div>
      <p className="mt-4 text-xs leading-6 text-muted">
        {t("recallPolicy.scope")}
      </p>
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2 text-xs text-accent">
        <ConfigLink config={{ key: "memory_recall_adaptive_enabled" }}>{t("recallPolicy.adaptive")}</ConfigLink>
        <Link to="/models?tab=judgment" className="hover:underline">{t("recallPolicy.judgment")}</Link>
      </div>
    </Card>
  );
}
