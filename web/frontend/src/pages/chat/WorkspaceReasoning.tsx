import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Brain, ChevronDown } from "lucide-react";
import { usePriorities } from "@/components/models/ModelSelect";
import { useRefreshModels } from "@/lib/model-queries";
import { ReasoningDefaults, type ReasoningSettings } from "@/components/models/ReasoningDefaults";
import { ReasoningEffortOptions } from "@/components/common/ReasoningEffortSelect";
import { Button, Select } from "@/components/ui";
import { PopoverContent } from "@/components/ui/PopoverContent";
import { modelsApi } from "@/lib/api";
import type { ModelPriorityItem, ReplyPreference } from "@/lib/types";
import { useChatStore } from "@/stores/chat-store";

export function useReplyReasoning(chatId: string) {
  const models = usePriorities().data?.chat;
  const model = models?.find((m) => m.is_default && m.enabled !== false) ?? models?.find((m) => m.enabled !== false);
  const choice = useChatStore((s) => model && s.buckets[chatId]?.replyEfforts?.[model.id]);
  const levels = model?.reasoning_levels ?? [];
  const applicable = choice === "model" || (choice === "auto" && levels.length >= 2) || levels.some((v) => v === choice);
  const preference = model?.supports_reasoning && choice && applicable ? { model_id: model.id, effort: choice } : undefined;
  return { model, preference, chatId };
}

function GlobalSettings({ model }: { model: ModelPriorityItem }) {
  const { t } = useTranslation("models");
  const refresh = useRefreshModels();
  const [changes, setChanges] = useState<ReasoningSettings>({});
  const save = useMutation({
    mutationFn: () => modelsApi.update(model.id, changes),
    onSuccess: async () => { await refresh(); setChanges({}); },
  });
  return <fieldset disabled={save.isPending} className="space-y-3 border-t border-border pt-3">
    <ReasoningDefaults model={model} value={{ ...model, ...changes }}
      onChange={(patch) => { save.reset(); setChanges((old) => ({ ...old, ...patch })); }} />
    <Button type="button" size="sm" className="w-full" disabled={!Object.keys(changes).length} loading={save.isPending}
      onClick={() => save.mutate()}>{t(save.isSuccess ? "effortSaved" : "effortSaveGlobal")}</Button>
  </fieldset>;
}

export function WorkspaceReasoning({ model, preference, chatId }: {
  model: ModelPriorityItem; preference?: ReplyPreference; chatId: string;
}) {
  const { t } = useTranslation("models");
  const change = useChatStore((s) => s.setReplyEffort);
  const levels = model.reasoning_levels ?? [];
  const choice = preference?.effort;
  const auto = choice === "auto" || (!choice && model.reply_reasoning_auto && levels.length >= 2);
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
    <PopoverContent side="top" align="start" aria-label={t("reasoningEffort")} className="w-[330px] space-y-3 p-4">
      <h3 className="truncate text-sm font-semibold">{model.id}</h3>
      <label className="block space-y-1 text-xs font-medium">
        <span>{t("effortSession")}</span>
        <Select className="w-full" aria-label={t("effortSession")} value={choice ?? ""} onChange={(event) => {
          const value = event.target.value;
          change(chatId, model.id, value === "model" || value === "auto" ? value : levels.find((v) => v === value));
        }}>
          <option value="">{t("effortFollow")}</option>
          {levels.length >= 2 && <option value="auto">{t("effortAuto")}</option>}
          {(model.reply_reasoning_auto || choice === "model") && <option value="model">{t("effortFixed")}</option>}
          <ReasoningEffortOptions t={t} levels={levels} switchOnly={model.reasoning_switch_only} />
        </Select>
      </label>
      <p className="text-xs leading-relaxed text-muted">{t("effortSessionHint")}</p>
      <GlobalSettings model={model} />
    </PopoverContent>
  </Popover.Root>;
}
