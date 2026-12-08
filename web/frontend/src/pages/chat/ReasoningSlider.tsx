import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button, Switch } from "@/components/ui";
import { effortKey } from "@/lib/reply-reasoning";
import type { ModelPriorityItem, ReasoningEffort } from "@/lib/types";

/** 手动模式只显示当前协约支持的档位。拖动时本地预览，松手后提交一次。 */
export function ReasoningSlider({ model, value, pending, onChange }: {
  model: ModelPriorityItem; value?: ReasoningEffort; pending: boolean; onChange: (value: ReasoningEffort) => void;
}) {
  const { t } = useTranslation("models");
  const levels = model.reasoning_levels ?? [];
  const [preview, setPreview] = useState<ReasoningEffort>();
  const dragging = useRef(false);
  const active = preview ?? value ?? levels.find((level) => level === model.reasoning_effort);
  const name = (level: ReasoningEffort) => t(model.reasoning_switch_only && level !== "off" ? "effortOn" : effortKey(level));
  const title = active ? name(active) : t("effortChoose");
  const index = active ? levels.indexOf(active) : -1;
  const first = levels[0];
  const last = levels[levels.length - 1];
  const enabledLevel = levels.find((level) => level !== "off");

  function commit(level: ReasoningEffort | undefined) {
    dragging.current = false;
    setPreview(undefined);
    if (!pending && level && level !== value) onChange(level);
  }

  return <div className="space-y-1">
    {model.reasoning_switch_only && enabledLevel && levels.includes("off") ? (
      <div className="flex items-center justify-between text-sm">
        <span>{t("deepThinking")}</span>
        <Switch label={t("effortSession")} checked={active !== "off"} disabled={pending}
          onChange={(enabled) => commit(enabled ? enabledLevel : "off")} />
      </div>
    ) : first && levels.length === 1 ? (
      <Button size="sm" className="w-full" disabled={pending || value === first}
        onClick={() => commit(first)}>{t("effortUse", { level: name(first) })}</Button>
    ) : first && last && <>
      <div className="text-center text-sm font-semibold text-heading">{title}</div>
      <div className="effort-slider" data-selected={index >= 0}>
        <div className="effort-track" aria-hidden="true">
          <div className="effort-fill" style={{ width: Math.max(0, index) * 100 / (levels.length - 1) + "%" }} />
          {levels.map((level, i) => <i key={level} className={i < index ? "is-filled" : ""}
            style={{ left: i * 100 / (levels.length - 1) + "%" }} />)}
        </div>
        <input type="range" aria-label={t("effortSession")} aria-valuetext={title}
          min={0} max={levels.length - 1} step={1} value={Math.max(0, index)} disabled={pending}
          onPointerDown={(event) => {
            dragging.current = true;
            event.currentTarget.setPointerCapture(event.pointerId);
          }}
          onChange={(event) => {
            const level = levels[event.currentTarget.valueAsNumber];
            if (dragging.current) setPreview(level);
            else commit(level);
          }}
          onKeyDown={(event) => {
            if (!active && ["Home", "ArrowLeft", "ArrowDown", "ArrowRight", "ArrowUp"].includes(event.key)) {
              event.preventDefault();
              commit(first);
            }
          }}
          onPointerUp={(event) => { if (dragging.current) commit(levels[event.currentTarget.valueAsNumber]); }}
          onLostPointerCapture={() => { dragging.current = false; setPreview(undefined); }} />
      </div>
      <div className="flex justify-between px-1 text-[11px] text-muted" aria-hidden="true">
        <span>{name(first)}</span><span>{name(last)}</span>
      </div>
    </>}
  </div>;
}
