import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Button, toast } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api/client";
import { operationApi } from "./api";
import type { DesktopControl, DesktopPreview } from "./types";

function TargetPreview({ preview }: { preview: DesktopPreview }) {
  const { t } = useTranslation("operation");
  const [expired, setExpired] = useState(false);
  const { width, height, boxes, image, operation_id } = preview;
  const radius = Math.max(4, Math.min(width, height) * 0.024);
  const label = t(image ? "control.location" : "control.diagram");
  if (expired) return <p className="text-xs text-muted">{t("control.expired")}</p>;
  return <figure className="space-y-1">
    <figcaption className="text-xs text-muted">{label} · {preview.action}</figcaption>
    <svg role="img" aria-label={label} viewBox={`0 0 ${width} ${height}`}
      className="max-h-72 w-full rounded-md border border-border bg-hover">
      {image ? <image href={operationApi.preview(operation_id)} width={width} height={height}
        onError={() => setExpired(true)} /> : <rect width={width} height={height} fill="currentColor" fillOpacity={.08} />}
      {boxes.map(([x, y, w, h], index) =>
        <g key={index} stroke="#e53646" strokeWidth={Math.max(1, radius / 6)}
          fill="#ff4646" fillOpacity={.18} style={{ filter: "drop-shadow(0 0 1px white)" }}>
          {w === 1 && h === 1
            ? <><circle cx={x} cy={y} r={radius} /><circle cx={x} cy={y} r={radius / 6} /></>
            : <rect x={x} y={y} width={w} height={h} rx={Math.min(6, h / 4)} />}
          {boxes.length > 1 && <text x={x} y={y - radius * 1.25} fontSize={radius * 1.4} textAnchor="middle"
            fill="#e53646" strokeWidth={0} fillOpacity={1}>{index + 1}</text>}
        </g>)}
    </svg>
  </figure>;
}

/** 分享范围和只指路由用户切换，倒计时内可放弃，服务端复核开始选择时的代次。 */
export function DesktopPolicyPanel({ control }: { control: DesktopControl }) {
  const { t } = useTranslation("operation");
  const cache = useQueryClient();
  const [seconds, setSeconds] = useState(0);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const policy = useMutation({
    mutationFn: ({ action, revision }: { action: Parameters<typeof operationApi.policy>[0]; revision: number }) =>
      operationApi.policy(action, revision),
    onSuccess: ({ data }) => { if (!data.ok) toast.error(String(data.error || t("control.failed"))); },
    onError: (error) => toast.error(apiErrorMessage(error, t("control.failed"))),
    onSettled: () => cache.invalidateQueries({ queryKey: ["operationStatus"] }),
  });
  useEffect(() => () => { if (timer.current) clearInterval(timer.current); }, []);
  const selectWindow = () => {
    if (timer.current) {
      clearInterval(timer.current);
      timer.current = null;
      setSeconds(0);
      return;
    }
    let remaining = 4;
    setSeconds(remaining);
    timer.current = setInterval(() => {
      setSeconds(--remaining);
      if (remaining || !timer.current) return;
      clearInterval(timer.current);
      timer.current = null;
      policy.mutate({ action: "pin", revision: control.revision });
    }, 1000);
  };
  const busy = !!control.active || policy.isPending;
  return <div className="space-y-2 rounded-md border border-border p-3">
    <div className="flex flex-wrap items-center gap-2">
      <Button size="sm" aria-pressed={!!control.guide_only} disabled={busy || !!seconds}
        onClick={() => policy.mutate({ action: control.guide_only ? "execute" : "guide", revision: control.revision })}>
        {t(control.guide_only ? "control.execute" : "control.guide")}
      </Button>
      <Button size="sm" aria-pressed={!!control.window_only} disabled={busy && !seconds}
        onClick={control.window_only ? () => policy.mutate({ action: "unpin", revision: control.revision }) : selectWindow}>
        {t(control.window_only ? "control.unpin" : seconds ? "control.cancelPin" : "control.pin")}
      </Button>
      <span className="text-xs font-medium" aria-live="polite">
        {seconds ? t("control.countdown", { count: seconds }) :
          t(control.window_only ? "control.pinned" : "control.scopedByTool")}
      </span>
    </div>
    <p className="text-xs text-muted">{t(control.guide_only ? "control.guideHint" : "control.pinHint")}</p>
    {control.preview && <TargetPreview key={control.preview.operation_id} preview={control.preview} />}
  </div>;
}
