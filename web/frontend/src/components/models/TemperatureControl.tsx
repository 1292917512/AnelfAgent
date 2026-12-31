import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { RotateCcw } from "lucide-react";
import type { TemperatureCapability } from "@/lib/types";

/** 拖动只预览，松手或键盘操作才提交。空值保留继承语义，包括继承到 0 的情况。 */
export function TemperatureControl({ value, onChange, inherited, capability, thinking = false, label, reset }: {
  value?: number | null; onChange: (value: number | null) => void; inherited?: number | null;
  capability?: TemperatureCapability; thinking?: boolean; label: string; reset: string;
}) {
  const { t } = useTranslation("models");
  const [preview, setPreview] = useState<number>();
  const dragging = useRef(false);
  const min = thinking ? capability?.thinking_min ?? 0 : 0;
  const max = capability?.exclusive_max ? 1.99 : 2;
  const selected = preview ?? value ?? inherited;
  const actual = selected == null ? undefined : Math.max(min, selected);
  const title = actual == null ? t("sampling.default") : String(actual);

  function commit(next: number) {
    dragging.current = false;
    setPreview(undefined);
    if (next !== value) onChange(next);
  }

  return <div className="space-y-2">
    <div className="flex items-center justify-between gap-2 text-sm">
      <span className="font-medium text-heading">{label}</span>
      <span className="rounded-md bg-secondary px-2 py-0.5 font-medium tabular-nums text-heading">{title}</span>
    </div>
    <div className="effort-slider" data-selected={actual != null}>
      <div className="effort-track" aria-hidden="true">
        <div className="effort-fill" style={{ width: ((Math.min(actual ?? min, max) - min) * 100 / (max - min)) + "%" }} />
      </div>
      <input type="range" min={min} max={max} step={0.01} value={actual ?? ""}
        aria-label={label} aria-valuetext={title}
        onPointerDown={event => {
          dragging.current = true;
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onChange={event => {
          const next = event.currentTarget.valueAsNumber;
          if (dragging.current) setPreview(next);
          else commit(next);
        }}
        onPointerUp={event => { if (dragging.current) commit(event.currentTarget.valueAsNumber); }}
        onLostPointerCapture={() => { dragging.current = false; setPreview(undefined); }} />
    </div>
    <div className="flex justify-between text-xs text-muted">
      <span>{min} · {t("sampling.steady")}</span>
      <span>{t("sampling.varied")} · {max}</span>
    </div>
    {!!capability?.thinking_min && <p className="text-xs leading-relaxed text-muted">
      {t("sampling.minimum", { value: capability.thinking_min })}
    </p>}
    <button type="button" disabled={value == null} onClick={() => onChange(null)}
      className="inline-flex min-h-8 items-center gap-1.5 text-xs text-accent hover:underline disabled:text-muted disabled:no-underline">
      <RotateCcw size={13} aria-hidden />{reset}
    </button>
  </div>;
}
