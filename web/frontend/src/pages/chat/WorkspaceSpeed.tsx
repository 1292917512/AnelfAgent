import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import { useMutation } from "@tanstack/react-query";
import { Zap } from "lucide-react";
import { useTranslation } from "react-i18next";
import { TabBar } from "@/components/common/TabBar";
import { SpeedDefaults, SpeedPicker } from "@/components/models/SpeedControls";
import { PopoverContent } from "@/components/ui/PopoverContent";
import { chatApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import { ModelDefaultsForm } from "@/components/models/ModelDefaultsForm";
import { speedKey } from "@/lib/reply-reasoning";
import type { ModelPriorityItem, ReplySpeed, ReplySpeedSettings } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/chat-store";

type Scope = "session" | "global";

function ModelSpeedDefaults({ model }: { model: ModelPriorityItem }) {
  const { t } = useTranslation("models");
  return <ModelDefaultsForm<ReplySpeedSettings> model={model} hint={t("speed.defaultHint")} failure={t("speed.failed")}>
    {(draft, patch) => <SpeedDefaults model={model} value={draft} onChange={patch} />}
  </ModelDefaultsForm>;
}

export function WorkspaceSpeed({ chatId, model, choice }: {
  chatId: string; model: ModelPriorityItem; choice?: ReplySpeed;
}) {
  const { t } = useTranslation("models");
  const setSpeed = useChatStore(state => state.setReplySpeed);
  const [scope, setScope] = useState<Scope>("session");
  const update = useMutation({
    mutationFn: async (speed?: ReplySpeed) => {
      await chatApi.updateReplySpeed(chatId, model.id, speed, model.speed_scope);
      setSpeed(chatId, speedKey(model), speed);
    },
    retry: false,
  });
  const levels = model.speed_levels ?? [];
  if (!levels.length) return null;
  const inherited = model.reply_speed ?? "standard";
  const current = choice ?? inherited;
  const boosted = current !== "standard";
  const title = t("speed.title");
  return <Popover.Root onOpenChange={open => { if (!open) setScope("session"); }}>
    <Popover.Trigger asChild>
      <button type="button" aria-label={title} data-speed={current}
        title={t("speed.current", { mode: t(`speed.${current}`), scope: t(choice ? "sessionOnly" : "modelDefaults") })}
        className={cn("composer-speed inline-flex h-8 min-w-8 shrink-0 items-center justify-center rounded-lg px-1.5 hover:bg-hover",
          boosted ? "bg-accent/10 text-accent" : "text-muted hover:text-heading")}>
        <Zap aria-hidden size={16} fill={boosted ? "currentColor" : "none"} />
        {current === "ultrafast" && <Zap aria-hidden className="-ml-1" size={12} fill="currentColor" />}
      </button>
    </Popover.Trigger>
    <PopoverContent side="top" align="start" aria-label={title} className="w-80 max-w-[calc(100vw-2rem)] space-y-3 overflow-y-auto p-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-heading">{title}</h3>
        <span className="min-w-0 truncate text-xs text-muted" title={model.id}>{model.id}</span>
      </div>
      <TabBar<Scope> fill activeTab={scope} onChange={setScope} tabs={[
        { key: "session", label: t("sessionOnly") }, { key: "global", label: t("modelDefaults") },
      ]} />
      {scope === "global" ? <ModelSpeedDefaults model={model} /> :
        <fieldset className="min-w-0 space-y-3" disabled={update.isPending}>
          <div className="flex items-center justify-between gap-2 text-xs text-muted">
            <span>{t("speed.inherited", { mode: t(`speed.${inherited}`) })}</span>
            {choice && <button type="button" className="shrink-0 text-accent hover:underline"
              onClick={() => update.mutate(undefined)}>{t("speed.reset")}</button>}
          </div>
          <SpeedPicker levels={levels} value={current} onChange={speed => update.mutate(speed)} />
          <p className="text-xs leading-relaxed text-muted">
            {t(model.speed_fallback ? "speed.retryOn" : "speed.retryOff")}
          </p>
          {update.error && <p role="alert" className="text-xs text-danger">{apiErrorMessage(update.error, t("speed.failed"))}</p>}
        </fieldset>}
    </PopoverContent>
  </Popover.Root>;
}
