import { useTranslation } from "react-i18next";
import { ChevronDown, ChevronRight, Copy, Pencil, Pin, Scan, TextCursorInput, Trash2, Wand2 } from "lucide-react";
import type { ModelConfig } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Button, Switch } from "@/components/ui";
import { ModelBadges } from "./shared";
import { useModelPin } from "@/components/models/ModelSelect";

/** 单个模型卡片：头部徽标 + 展开只读摘要；编辑在 ModelEditorDialog 中进行 */
import { Availability, canSelect } from "@/components/models/Availability";

export function ModelCard({
  providerEnabled = true,
  accountEnabled,
  onEnable,
  model,
  expanded,
  onToggle,
  onEdit,
  onCopy,
  onRename,
  onProbe,
  onAutoConfig,
  onRemove,
  testResult,
  isPending,
  disabled,
}: {
  accountEnabled?: boolean;
  providerEnabled?: boolean;
  onEnable?: (enabled: boolean) => void;
  model: ModelConfig;
  expanded: boolean;
  onToggle: () => void;
  onEdit: () => void;
  onCopy: () => void;
  onRename: () => void;
  onProbe: () => void;
  onAutoConfig: () => void;
  onRemove: () => void;
  testResult: string;
  isPending: boolean;
  disabled: boolean;
}) {
  const { t } = useTranslation(["models", "common"]);

  const pin = useModelPin();
  const level = model.reasoning_levels?.find((value) => value === model.reasoning_effort);
  const details: Array<[string, string]> = [
    [t("modelFields.context_window"), model.context_window ? String(model.context_window) : "—"],
    ...(accountEnabled === undefined ? [
      [t("modelFields.max_tokens"), model.max_tokens != null ? String(model.max_tokens) : "—"],
      [t("sampling.title"), model.temperature_capability?.state === "fixed"
        ? t("sampling.fixedShort", { value: model.temperature_capability.fixed })
        : model.temperature != null ? String(model.temperature) : t("sampling.default")],
    ] as Array<[string, string]> : []),
    [t("endpointLabel"), t(`chatProtocol.${model.chat_protocol ?? "chat_completions"}`)],
    [
      t("reasoningEffort"),
      model.supports_reasoning
        ? model.reply_reasoning_auto && (model.reasoning_levels?.length ?? 0) >= 2 ? t("effortAuto") : level
          ? t(`effort${level.charAt(0).toUpperCase()}${level.slice(1)}`)
          : t("effortProviderDefault")
        : "—",
    ],
  ];
  const extraCount =
    Object.keys(model.extra_body ?? {}).length +
    Object.keys(model.request_params ?? {}).length +
    Object.keys(model.extra_headers ?? {}).length;

  return (
    <div className={cn(
      "rounded-md border transition-[color,background-color,border-color,box-shadow,opacity]",
      expanded ? "border-accent2 bg-elevated" : "border-border bg-elevated hover:border-border-strong",
      !model.enabled && "opacity-60",
    )}>
      <div className="flex items-center justify-between gap-2 p-3">
        <button type="button" aria-expanded={expanded} onClick={onToggle} className="flex flex-1 items-center gap-2 min-w-0 flex-wrap text-left">
          {expanded ? <ChevronDown size={14} className="text-accent2 shrink-0" /> : <ChevronRight size={14} className="text-muted shrink-0" />}
          <span className="text-sm font-medium text-heading truncate">{model.id}</span>
          <span className="text-xs text-muted truncate hidden sm:inline">{model.model}</span>
          {!model.enabled && (
            <span className="text-[10px] px-1.5 py-0.5 rounded-full bg-secondary text-muted border border-border">
              {t("disabled")}
            </span>
          )}
          <ModelBadges model={model} />
          <Availability item={model} />
        </button>
        {onEnable && <Switch checked={model.enabled} disabled={disabled || !providerEnabled || accountEnabled === false}
          label={t("account.model", { name: model.id })} onChange={onEnable} />}
        <Button variant="ghost" size="icon" disabled={disabled} onClick={onCopy}
          title={t("copyAction", { name: model.id })} className="shrink-0 pointer-coarse:size-11">
          <Copy size={15} />
        </Button>
        <button
          onClick={onRemove}
          disabled={disabled}
          aria-label={t("deleteModel")}
          className="grid size-8 shrink-0 place-items-center rounded-md text-muted transition-colors hover:text-danger pointer-coarse:size-11"
        >
          <Trash2 size={13} />
        </button>
      </div>

      {expanded && (
        <div className="border-t border-border p-3 space-y-3">
          <div className="flex gap-2 flex-wrap">
            <Button variant="primary" size="sm" disabled={disabled} onClick={onEdit}>
              <Pencil size={12} /> {t("common:edit")}
            </Button>
            {providerEnabled && accountEnabled !== false && canSelect(model) && model.model_types.includes("chat") && model.supports_tools && model.enabled &&
              <Button variant="secondary" size="sm" disabled={disabled || model.is_default} loading={pin.isPending}
                onClick={() => pin.mutate({ modelType: "chat", modelId: model.id })}>
                <Pin size={12} />{t(model.is_default ? "defaultModel" : "setChatDefault")}
              </Button>}
            <Button variant="secondary" size="sm" disabled={disabled} onClick={onRename}>
              <TextCursorInput size={14} /> {t("renameModel")}
            </Button>
            {accountEnabled === undefined && model.model_types.includes("chat") && <Button variant="secondary" size="sm" onClick={onProbe} disabled={disabled || !providerEnabled || !model.enabled} loading={isPending}>
              <Scan size={12} /> {t("probeCapability")}
            </Button>}
            {accountEnabled === undefined && <Button variant="secondary" size="sm" onClick={onAutoConfig} disabled={disabled} className="border-accent text-accent hover:bg-accent-subtle">
              <Wand2 size={12} /> {t("autoConfig")}
            </Button>}
          </div>

          <div className="grid grid-cols-2 md:grid-cols-3 gap-x-4 gap-y-1.5">
            {details.map(([k, v]) => (
              <p key={k} className="text-xs truncate">
                <span className="text-muted">{k}: </span>
                <span className="text-foreground">{v}</span>
              </p>
            ))}
            <p className="text-xs truncate">
              <span className="text-muted">{t("extendedParams")}: </span>
              <span className="text-foreground">
                {extraCount > 0 ? t("extendedParamsCount", { count: extraCount }) : "—"}
              </span>
            </p>
          </div>

          {testResult && <div className="p-2 rounded bg-card border border-border text-xs text-foreground break-all">{testResult}</div>}
        </div>
      )}
    </div>
  );
}
