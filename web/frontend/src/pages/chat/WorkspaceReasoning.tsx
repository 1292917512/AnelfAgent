import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Brain, ChevronDown } from "lucide-react";
import { useGenerateThinking, useRefreshModels } from "@/lib/model-queries";
import { GenerateThinking, JevSwitch } from "@/components/models/ThinkingControls";
import { chatPreference, effortKey } from "@/lib/reply-reasoning";
import { useEffortModel } from "@/components/common/ReasoningEffortSelect";
import { apiErrorMessage } from "@/lib/api/client";
import { Switch } from "@/components/ui";
import { ReasoningSlider } from "./ReasoningSlider";
import { PopoverContent } from "@/components/ui/PopoverContent";
import { chatApi, modelsApi } from "@/lib/api";
import type { ModelPriorityItem, ReplyPreference } from "@/lib/types";
import { useChatStore } from "@/stores/chat-store";

export function useReplyReasoning(chatId: string) {
  const model = useEffortModel();
  const choice = useChatStore((s) => model && s.buckets[chatId]?.replyEfforts?.[model.id]);
  return { model, preference: chatPreference(model, choice), chatId };
}

export function WorkspaceReasoning({ model, preference, chatId }: {
  model: ModelPriorityItem; preference?: ReplyPreference; chatId: string;
}) {
  const { t } = useTranslation("models");
  const change = useChatStore((s) => s.setReplyEffort);
  const refresh = useRefreshModels();
  const generation = useGenerateThinking(model.id);
  const levels = model.reasoning_levels ?? [];
  const choice = preference?.effort;
  const manual = choice === "model" ? undefined : choice;
  const auto = !choice && !!model.reply_reasoning_auto && levels.length >= 2;
  const [choosing, setChoosing] = useState(false);
  const useDefault = !manual && !choosing;
  const update = useMutation({
    mutationFn: async (effort?: ReplyPreference["effort"]) => {
      await chatApi.updateReplyReasoning(chatId, model.id, effort);
      change(chatId, model.id, effort);
      setChoosing(false);
    },
  });
  const toggle = useMutation({
    mutationFn: async (enabled: boolean) => {
      if (!!model.reply_reasoning_auto !== enabled) {
        await modelsApi.update(model.id, { reply_reasoning_auto: enabled });
      }
      // 手动档位优先于自动建议。明确开启自动时，同时解除本会话的覆盖。
      if (enabled && choice) await update.mutateAsync(undefined);
      setChoosing(false);
    },
    onSettled: refresh,
  });
  const pending = update.isPending || toggle.isPending;
  const label = auto ? t("effortAutoShort") : !manual ? t("effortDefault")
    : model.reasoning_switch_only && manual !== "off" ? t("effortOn") : t(effortKey(manual));
  const error = update.error ?? toggle.error;
  return <Popover.Root onOpenChange={(open) => { if (!open) setChoosing(false); }}>
    <Popover.Trigger asChild>
      <button type="button" aria-label={t("reasoningEffort")} title={t(choice ? "effortSession" : "effortGlobal")}
        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-1.5 text-xs text-muted hover:bg-hover hover:text-heading">
        <Brain size={14} className={choice ? "text-accent" : ""} />
        <span className="composer-reasoning-label">{label}</span><ChevronDown size={12} />
      </button>
    </Popover.Trigger>
    <PopoverContent side="top" align="start" aria-label={t("reasoningEffort")} className="w-80 max-w-[calc(100vw-2rem)] space-y-3 p-3">
      <h3 className="truncate text-sm font-semibold text-heading" title={model.id}>{model.id}</h3>
      <JevSwitch model={model} value={auto} disabled={pending} onChange={toggle.mutate} />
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
          <ReasoningSlider model={model} value={update.isPending && update.variables !== "model" ? update.variables : manual}
            pending={pending} onChange={update.mutate} />
        </div>}
      </>}
      {error && <p role="alert" className="break-words text-xs text-danger">{apiErrorMessage(error, t("effortSaveFailed"))}</p>}
      <GenerateThinking model={model} generation={generation} />
    </PopoverContent>
  </Popover.Root>;
}
