import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Brain, ChevronDown } from "lucide-react";
import { useGenerateThinking, useRefreshModels } from "@/lib/model-queries";
import { GenerateThinking, JevSwitch } from "@/components/models/ThinkingControls";
import { chatPreference } from "@/lib/reply-reasoning";
import { ReasoningEffortOptions, useEffortModel } from "@/components/common/ReasoningEffortSelect";
import { Select } from "@/components/ui";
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
  const toggle = useMutation({
    mutationFn: (reply_reasoning_auto: boolean) => modelsApi.update(model.id, { reply_reasoning_auto }),
    onSuccess: refresh,
  });
  const levels = model.reasoning_levels ?? [];
  const choice = preference?.effort;
  const auto = !choice && model.reply_reasoning_auto && levels.length >= 2;
  const update = useMutation({
    mutationFn: (effort?: ReplyPreference["effort"]) => chatApi.updateReplyReasoning(chatId, model.id, effort),
    onSuccess: (_, effort) => change(chatId, model.id, effort),
  });
  const effective = (!choice || choice === "model") ? model.reasoning_effort : choice;
  const available = levels.find((v) => v === effective);
  const label = auto ? t("effortAutoShort") : !available ? t("effortDefault")
    : model.reasoning_switch_only && available !== "off" ? t("effortOn")
      : t(`effort${available.charAt(0).toUpperCase()}${available.slice(1)}`);
  return <Popover.Root>
    <Popover.Trigger asChild>
      <button type="button" aria-label={t("reasoningEffort")} title={t(choice ? "effortSession" : "effortGlobal")}
        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-1.5 text-xs text-muted hover:bg-hover hover:text-heading">
        <Brain size={14} className={choice ? "text-accent" : ""} />
        <span className="hidden sm:inline">{label}</span><ChevronDown size={12} />
      </button>
    </Popover.Trigger>
    <PopoverContent side="top" align="start" aria-label={t("reasoningEffort")} className="w-72 max-w-[calc(100vw-2rem)] space-y-3 p-3">
      <h3 className="truncate text-sm font-semibold">{model.id}</h3>
      <label className="block space-y-1 text-xs font-medium">
        <span>{t("effortSession")}</span>
        <Select className="w-full" aria-label={t("effortSession")} disabled={update.isPending || !levels.length} value={choice ?? ""} onChange={(event) => {
          const value = event.target.value;
          update.mutate(value === "model" ? value : levels.find((v) => v === value));
        }}>
          <option value="">{t(!levels.length ? "effortProviderDefault" : model.reply_reasoning_auto ? "effortFollowAuto" : "effortFollow")}</option>
          {(model.reply_reasoning_auto || choice === "model") && <option value="model">{t("effortFixed")}</option>}
          <ReasoningEffortOptions model={model} />
        </Select>
      </label>
      <JevSwitch model={model} value={model.reply_reasoning_auto} disabled={toggle.isPending} onChange={toggle.mutate} />
      <GenerateThinking model={model} generation={generation} />
    </PopoverContent>
  </Popover.Root>;
}
