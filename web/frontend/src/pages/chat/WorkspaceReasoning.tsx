import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Brain, ChevronDown } from "lucide-react";
import { TabBar } from "@/components/common/TabBar";
import { useGenerateThinking } from "@/lib/model-queries";
import { GenerateThinking, JevSwitch } from "@/components/models/ThinkingControls";
import { effortKey } from "@/lib/reply-reasoning";
import { GlobalReasoning } from "./GlobalReasoning";
import { apiErrorMessage } from "@/lib/api/client";
import { Switch } from "@/components/ui";
import { ReasoningSlider } from "./ReasoningSlider";
import { PopoverContent } from "@/components/ui/PopoverContent";
import { chatApi } from "@/lib/api";
import type { ModelPriorityItem, ReplyPreference } from "@/lib/types";
import { useChatStore } from "@/stores/chat-store";

type Scope = "session" | "global";

export function WorkspaceReasoning({ model, preference, chatId }: {
  model: ModelPriorityItem; preference?: ReplyPreference; chatId: string;
}) {
  const { t } = useTranslation("models");
  const change = useChatStore((s) => s.setReplyEffort);
  const [scope, setScope] = useState<Scope>("session");
  const generation = useGenerateThinking(model.id);
  const levels = model.reasoning_levels ?? [];
  const choice = preference?.effort === "inherit" ? undefined : preference?.effort;
  const manual = choice === "model" || choice === "session_auto" ? undefined : choice;
  const auto = (choice === "session_auto" || (!choice && !!model.reply_reasoning_auto)) && levels.length >= 2;
  const [choosing, setChoosing] = useState(false);
  const useDefault = !manual && !choosing;
  const update = useMutation({
    mutationFn: async (effort?: ReplyPreference["effort"]) => {
      await chatApi.updateReplyReasoning(chatId, model.id, effort);
      change(chatId, model.id, effort);
      setChoosing(false);
    },
  });
  const pending = update.isPending;
  const preview = pending && update.variables ? levels.find(level => level === update.variables) : undefined;
  const inherited = levels.find(level => level === model.reply_effort);
  const label = auto ? t("effortAutoShort") : !manual ? t("effortDefault")
    : model.reasoning_switch_only && manual !== "off" ? t("effortOn") : t(effortKey(manual));
  const error = update.error;
  return <Popover.Root onOpenChange={(open) => { if (!open) { setChoosing(false); setScope("session"); } }}>
    <Popover.Trigger asChild>
      <button type="button" aria-label={t("reasoningEffort")} title={t(choice ? "effortSession" : "effortGlobal")}
        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-1.5 text-xs text-muted hover:bg-hover hover:text-heading">
        <Brain size={14} className={choice ? "text-accent" : ""} />
        <span className="composer-reasoning-label">{label}</span><ChevronDown size={12} />
      </button>
    </Popover.Trigger>
    <PopoverContent side="top" align="start" aria-label={t("reasoningEffort")} className="w-80 max-w-[calc(100vw-2rem)] space-y-3 overflow-y-auto p-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="truncate text-sm font-semibold text-heading" title={model.id}>{model.id}</h3>
        {choice && scope === "session" && <button type="button" disabled={pending}
          className="shrink-0 text-xs text-accent underline" title={t("clearEffort")} aria-label={t("clearEffort")}
          onClick={() => update.mutate(undefined)}>{t("resetEffort")}</button>}
      </div>
      <TabBar<Scope> fill activeTab={scope} onChange={setScope} tabs={[
        { key: "session", label: t("sessionOnly") }, { key: "global", label: t("modelDefaults") },
      ]} />
      {scope === "global" ? <GlobalReasoning model={model} /> : <>
      <JevSwitch model={model} value={auto} disabled={pending}
        onChange={enabled => update.mutate(enabled ? "session_auto" : model.reply_reasoning_auto ? "model" : undefined)} />
      {inherited && !manual && !auto && <p className="text-xs text-muted">
        {t("inheritedEffort", { level: t(effortKey(inherited)) })}
      </p>}
      {!auto && <>
        <div className="flex items-center justify-between gap-2 text-sm">
          <span>{t("effortUseDefault")}</span>
          <Switch label={t("effortUseDefault")} checked={useDefault} disabled={pending || !levels.length}
            onChange={(follow) => {
              if (!follow) setChoosing(true);
              else if (manual) update.mutate(model.reply_reasoning_auto ? "model" : undefined);
              else setChoosing(false);
            }} />
        </div>
        {!useDefault && levels.length > 0 && <div className="border-t border-border pt-3">
          <ReasoningSlider model={model} value={preview ?? manual ?? inherited}
            pending={pending} onChange={update.mutate} />
        </div>}
      </>}
      {error && <p role="alert" className="break-words text-xs text-danger">{apiErrorMessage(error, t("effortSaveFailed"))}</p>}
      <GenerateThinking model={model} generation={generation} />
      </>}
    </PopoverContent>
  </Popover.Root>;
}
