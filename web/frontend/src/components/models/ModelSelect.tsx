import { PopoverContent } from "@/components/ui/PopoverContent";
import { useRef, useState, type AriaAttributes } from "react";
import * as Popover from "@radix-ui/react-popover";
import { Command } from "cmdk";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Brain, Check, ChevronsUpDown, Eye, Pin, Search, TriangleAlert, Wrench } from "lucide-react";
import { modelsApi } from "@/lib/api";
import { modelPrioritiesQuery, useRefreshModels } from "@/lib/model-queries";
import type { ModelPriorityItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { QueryError } from "@/components/common/AsyncState";
import { Button } from "@/components/ui/Button";
import { Availability, canSelect } from "./Availability";

export function usePriorities() {
  return useQuery(modelPrioritiesQuery());
}

export function useModelPin() {
  const client = useQueryClient();
  const refresh = useRefreshModels();
  return useMutation({
    mutationFn: async ({ modelType, modelId }: { modelType: string; modelId: string }) => {
      if (modelType === "chat") { await modelsApi.setDefault(modelId); return; }
      const priorities = await client.fetchQuery(modelPrioritiesQuery());
      const rest = (priorities[modelType] ?? []).filter((item) => item.id !== modelId).map((item) => item.id);
      await modelsApi.setPriority(modelType, [modelId, ...rest]);
    },
    onSettled: refresh,
  });
}

function CapabilityIcons({ item }: { item: ModelPriorityItem }) {
  const { t } = useTranslation("models");
  return <span className="inline-flex shrink-0 items-center gap-1 text-muted">
    {item.supports_vision && <span title={t("capVision")}><Eye size={12} /></span>}
    {item.supports_tools && <span title={t("capTools")}><Wrench size={12} /></span>}
    {item.supports_reasoning && <span title={t("capReasoning")}><Brain size={12} /></span>}
  </span>;
}

export interface ModelSelectProps extends Pick<AriaAttributes, "aria-invalid" | "aria-describedby"> {
  modelType?: string;
  accepts?: (item: ModelPriorityItem) => boolean;
  inheritedId?: string;
  emptyLabel?: string;
  hint?: string;
  value?: string;
  onChange?: (modelId: string) => void;
  allowEmpty?: boolean;
  allowPin?: boolean;
  compact?: boolean;
  placeholder?: string;
  showDefaultWhenEmpty?: boolean;
  className?: string;
  disabled?: boolean;
  id?: string;
  label?: string;
}

const optionValue = (id: string) => JSON.stringify(["model", id]);
const DEFAULT_OPTION = JSON.stringify(["default"]);

/** Searchable model picker with explicit unavailable values and a separate default-model action. */
export function ModelSelect({
  modelType = "chat", value, onChange, allowEmpty = false, allowPin = true, compact = false,
  placeholder, showDefaultWhenEmpty = true, className, disabled = false, id, label, accepts, inheritedId, emptyLabel, hint, ...fieldAria
}: ModelSelectProps) {
  const { t } = useTranslation("models");
  const { t: tc } = useTranslation("common");
  const [open, setOpen] = useState(false);
  const [highlighted, setHighlighted] = useState("");
  const triggerRef = useRef<HTMLButtonElement>(null);
  const query = usePriorities();
  const pin = useModelPin();
  const items = (query.data?.[modelType] ?? []).filter(item => item.enabled !== false && (!accepts || accepts(item)));
  const defaultItem = items.find((item) => item.is_default) ?? items[0];
  const current = value || inheritedId;
  const selected = current ? items.find(item => item.id === current) : !allowEmpty && showDefaultWhenEmpty ? defaultItem : undefined;
  const unavailable = !!value && !!query.data && !items.some((item) => item.id === value);
  const follow = emptyLabel ?? t("followDefault");
  const display = value || selected?.id || (allowEmpty ? follow : placeholder ?? t("selectModel"));
  const focused = items.find((item) => optionValue(item.id) === highlighted);
  const focusedDefault = focused && (modelType === "chat" ? focused.is_default : focused.id === items[0]?.id);
  const select = (modelId: string) => {
    if (onChange) { onChange(modelId); setOpen(false); }
    else if (modelId) pin.mutate({ modelType, modelId }, { onSuccess: () => setOpen(false) });
  };

  return <Popover.Root open={open && !disabled} onOpenChange={(next) => {
    setOpen(next);
    if (next) setHighlighted(value ? optionValue(value) : allowEmpty ? DEFAULT_OPTION : selected ? optionValue(selected.id) : "");
  }}>
    <Popover.Trigger asChild>
      <button {...fieldAria} ref={triggerRef} type="button" id={id} disabled={disabled || pin.isPending} aria-label={label ?? t("selectModel")}
        className={cn("form-control flex items-center gap-2 bg-elevated hover:bg-hover",
          unavailable ? "border-warn/60" : "border-border hover:border-border-strong",
          compact ? "h-8 max-w-52 px-2.5 text-xs" : "h-9 w-full px-3", className)}>
        {value && hint && <Pin size={12} className="shrink-0 text-accent" aria-label={t("sessionOnly")} />}
        <span className="truncate" title={display}>{display}</span>
        {unavailable ? <TriangleAlert size={13} className="shrink-0 text-warn" aria-label={t("unavailableModel")} />
          : selected && (canSelect(selected) ? <CapabilityIcons item={selected} /> : <Availability item={selected} />)}
        <ChevronsUpDown size={13} className="ml-auto shrink-0 text-muted" />
      </button>
    </Popover.Trigger>

      <PopoverContent aria-label={label ?? t("selectModel")} align="start" sideOffset={6} collisionPadding={12}
        onKeyDown={(event) => {
          if (event.key !== "Escape") return;
          event.preventDefault(); event.stopPropagation(); setOpen(false);
          triggerRef.current?.focus({ preventScroll: true });
        }}
        className="flex w-[360px] flex-col overflow-hidden">
        <Command label={t("searchModels")} value={highlighted} onValueChange={setHighlighted} loop className="flex min-h-0 flex-col">
          <div className="integrated-field palette-search flex shrink-0 items-center gap-2 border-b border-border px-3">
            <Search size={15} className="shrink-0 text-muted" />
            <Command.Input aria-label={t("searchModels")} placeholder={t("searchModels")}
              className="h-11 min-w-0 flex-1 bg-transparent text-sm outline-none" />
          </div>
          {!onChange && modelType === "chat" && <p className="px-3 py-2 text-xs text-muted">{t("globalChatModelHint")}</p>}
          {hint && <p className="px-3 py-2 text-xs leading-relaxed text-muted">{hint}</p>}
          {selected?.account && <a className="block px-3 pb-2 text-xs text-accent underline" href={selected.account.usage_url}
            target="_blank" rel="noreferrer">{t("accountUsageLink", { title: selected.account.title })}</a>}
          {selected?.availability === "paused" && <p className="px-3 pb-2 text-xs text-warn">{t("account.paused")}</p>}
          {unavailable && <p className="px-3 py-2 text-xs text-warn">{t("unavailableHint", { model: value })}</p>}
          {query.error && <div className="p-2"><QueryError compact error={query.error} retry={() => void query.refetch()} /></div>}
          {query.isPending && <p role="status" className="p-4 text-sm text-muted">{tc("loading")}</p>}
          <Command.List aria-label={t("selectModel")} className="max-h-72 min-h-0 overflow-y-auto overscroll-contain p-1.5">
            {!query.isPending && !query.error && <Command.Empty className="px-3 py-6 text-center text-xs text-muted">{t("noMatchingModels")}</Command.Empty>}
            {allowEmpty && <Command.Item value={DEFAULT_OPTION} keywords={[follow]} onSelect={() => select("")}
              aria-label={follow} aria-description={inheritedId}
              className="flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-sm data-[selected=true]:bg-hover">
              <Check size={14} className={!value ? "text-accent" : "opacity-0"} />{follow}
              {inheritedId && <span className="ml-auto max-w-40 truncate text-xs text-muted">{inheritedId}</span>}
            </Command.Item>}
            {items.map((item, index) => <Command.Item key={item.id} value={optionValue(item.id)}
              disabled={pin.isPending || !canSelect(item) || (!onChange && modelType === "chat" && item.supports_tools === false)}
              keywords={[item.id, item.model, item.provider_name || item.provider_id].filter(Boolean)}
              onSelect={() => select(item.id)}
              className="flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2.5 data-[selected=true]:bg-accent-subtle data-[disabled=true]:opacity-50">
              <Check size={14} className={(allowEmpty ? value : selected?.id) === item.id ? "shrink-0 text-accent" : "shrink-0 opacity-0"} />
              <span className="min-w-0 flex-1">
                <span className="block break-words text-sm font-medium">{item.id}</span>
                <span className="mt-0.5 block truncate text-[11px] text-muted">{item.provider_name || item.provider_id}</span>
              </span>
              {canSelect(item) ? <CapabilityIcons item={item} /> : <Availability item={item} />}
              {(modelType === "chat" ? item.is_default : index === 0) && <Pin size={12} className="shrink-0 text-warn" aria-label={t("defaultModel")} />}
            </Command.Item>)}
          </Command.List>
        </Command>
        {allowPin && focused && <div className="shrink-0 border-t border-border p-2">
          <Button className="w-full" size="sm" loading={pin.isPending} disabled={!canSelect(focused) || !!focusedDefault || (modelType === "chat" && focused.supports_tools === false)}
            title={focused.id} onClick={() => pin.mutate({ modelType, modelId: focused.id })}>
            <Pin size={13} /><span className="truncate">{t(focusedDefault ? "alreadyDefault" : "pinSelected", { model: focused.id })}</span>
          </Button>
        </div>}
      </PopoverContent>

  </Popover.Root>;
}
