import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { Thermometer } from "lucide-react";
import { useTranslation } from "react-i18next";
import { TabBar } from "@/components/common/TabBar";
import { ModelDefaultsForm } from "@/components/models/ModelDefaultsForm";
import { TemperatureControl } from "@/components/models/TemperatureControl";
import { PopoverContent } from "@/components/ui/PopoverContent";
import { chatApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import { useRefreshModels } from "@/lib/model-queries";
import { temperatureKey } from "@/lib/reply-reasoning";
import type { ModelPriorityItem, ReplyPreference, UpdateModelConfig } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/chat-store";

type Scope = "session" | "global";

export function WorkspaceTemperature({ chatId, model, preference }: {
  chatId: string; model: ModelPriorityItem; preference?: ReplyPreference;
}) {
  const { t } = useTranslation("models");
  const setTemperature = useChatStore(state => state.setReplyTemperature);
  const [scope, setScope] = useState<Scope>("session");
  const refresh = useRefreshModels();
  const update = useMutation({
    mutationFn: async (temperature: number | null) => {
      await chatApi.updateReplyTemperature(chatId, model.id, temperature, model.temperature_scope);
      setTemperature(chatId, temperatureKey(model), temperature);
    },
    onError: () => { void refresh(); },
    retry: false,
  });
  const capability = model.temperature_capability;
  const choice = preference?.temperature;
  const inherited = model.reply_temperature ?? model.temperature;
  const effort = preference?.effort;
  const manual = effort && effort !== "inherit" && effort !== "model" && effort !== "session_auto";
  const thinking = (manual ? effort : model.reply_effort || model.reasoning_effort) !== "off";
  const title = t("sampling.title");
  const selected = choice ?? inherited;
  const current = selected == null ? t("sampling.default") : Math.max(selected, thinking ? capability?.thinking_min ?? 0 : 0);

  return <Popover.Root onOpenChange={open => { if (!open) setScope("session"); }}>
    <Popover.Trigger asChild>
      <button type="button" aria-label={title} title={t("sampling.current", { value: current })}
        data-temperature={choice ?? "inherit"}
        className={cn("composer-temperature inline-flex h-8 min-w-8 shrink-0 items-center justify-center gap-1 rounded-lg px-1.5 text-xs hover:bg-hover",
          choice != null ? "bg-accent/10 text-accent" : "text-muted hover:text-heading")}>
        <Thermometer aria-hidden size={16} />
        {choice != null && <span className="composer-reasoning-label tabular-nums">{current}</span>}
      </button>
    </Popover.Trigger>
    <PopoverContent side="top" align="start" aria-label={title} className="w-80 max-w-[calc(100vw-2rem)] space-y-3 overflow-y-auto p-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="shrink-0 text-sm font-semibold text-heading">{title}</h3>
        <span className="min-w-0 truncate text-xs text-muted" title={model.id}>{model.id}</span>
      </div>
      <TabBar<Scope> fill activeTab={scope} onChange={setScope} tabs={[
        { key: "session", label: t("sessionOnly") }, { key: "global", label: t("modelDefaults") },
      ]} />
      {scope === "global" ? <ModelDefaultsForm<Pick<UpdateModelConfig, "temperature">>
        model={model} hint={t("sampling.globalHint")} failure={t("sampling.failed")}>
        {(draft, patch) => <TemperatureControl label={t("sampling.model")} capability={capability}
          value={draft.temperature === undefined ? model.temperature : draft.temperature}
          reset={t("sampling.restore")} onChange={temperature => patch({ temperature })} />}
      </ModelDefaultsForm> : <fieldset className="min-w-0 space-y-2" disabled={update.isPending}>
        <p className="text-xs leading-relaxed text-muted">
          {t(model.reply_temperature != null ? "sampling.purposeHint" : "sampling.sessionHint",
            { value: inherited ?? t("sampling.default") })}
        </p>
        <TemperatureControl label={t("sampling.session")} capability={capability} thinking={thinking}
          value={update.isPending ? update.variables : choice} inherited={inherited}
          reset={t("sampling.reset")} onChange={update.mutate} />
        {update.error && <p role="alert" className="text-xs text-danger">{apiErrorMessage(update.error, t("sampling.failed"))}</p>}
      </fieldset>}
    </PopoverContent>
  </Popover.Root>;
}
