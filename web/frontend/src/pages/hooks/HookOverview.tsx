import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ArrowUpRight, Brain, MessageSquare, Webhook, Workflow } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { hooksApi } from "@/lib/api";
import { Card } from "@/components/common/Card";
import { HookExecutionRow } from "@/components/common/HookExecutionRow";
import { Button, EmptyState, LoadingBlock } from "@/components/ui";
import { ActivityDetailsProvider } from "../chat/activity/ActivityDetailsProvider";

export function HookOverview() {
  const { t } = useTranslation("settings");
  const [params] = useSearchParams();
  const query = useQuery({
    queryKey: ["hooks-config"],
    queryFn: () => hooksApi.get().then((r) => r.data),
    refetchInterval: 3000,
  });
  const stages = [
    { key: "prepare", icon: Brain, tab: "recall" },
    { key: "tools", icon: Webhook, tab: "user" },
    { key: "complete", icon: MessageSquare, tab: "llm" },
  ];
  const records = [
    ...(query.data?.execution?.active ?? []),
    ...(query.data?.execution?.recent ?? []),
  ];
  return (
    <ActivityDetailsProvider><div className="space-y-5">
      <div className="grid gap-3 lg:grid-cols-3">
        {stages.map(({ key, icon: Icon, tab }) => {
          const next = new URLSearchParams(params);
          next.set("tab", tab);
          return <Link key={key} to={{ search: next.toString() }} className="hook-stage group">
            <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-accent-subtle text-accent"><Icon size={18} /></span>
            <span className="min-w-0 flex-1"><span className="block text-sm font-semibold text-heading">{t(`hookFlow.stages.${key}.title`)}</span>
              <span className="mt-1 block text-xs leading-relaxed text-muted">{t(`hookFlow.stages.${key}.body`)}</span></span>
            <ArrowUpRight size={15} className="shrink-0 text-muted group-hover:text-accent" />
          </Link>;
        })}
      </div>
      <Card title={t("hookFlow.recent")} subtitle={t("hookFlow.retention")}>
        {query.isError ? (
          <Button variant="secondary" onClick={() => query.refetch()}>
            {t("common:retry")}
          </Button>
        ) : query.isPending ? (
          <LoadingBlock />
        ) : records.length ? (
          <div className="space-y-2">
            {records.slice(0, 30).map((run) => (
              <HookExecutionRow key={run.id} run={run} />
            ))}
          </div>
        ) : (
          <EmptyState icon={Workflow} title={t("hookFlow.empty")} />
        )}
      </Card>
    </div></ActivityDetailsProvider>
  );
}
