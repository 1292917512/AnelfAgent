import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Ear, Loader2, Play, Square } from "lucide-react";
import { apiErrorMessage, visionApi } from "@/lib/api";
import type { AcfunLiveMedia } from "../types";

function ago(seconds: number, language: string) {
  const format = new Intl.RelativeTimeFormat(language, { numeric: "auto" });
  if (seconds < 60) return format.format(-Math.floor(seconds), "second");
  if (seconds < 3600) return format.format(-Math.floor(seconds / 60), "minute");
  return format.format(-Math.floor(seconds / 3600), "hour");
}

/** 只读取已发布的帧，打开面板不会开始采样。 */
export function LiveMedia({ uid, media }: { uid: string; media: AcfunLiveMedia }) {
  const { t, i18n } = useTranslation("channel-acfun");
  const client = useQueryClient();
  const [failedUrl, setFailedUrl] = useState("");
  const watch = useMutation({
    mutationFn: () => visionApi.watch(media.watching ? "stop" : "start", media.source),
    onSuccess: () => Promise.all(["acfunLiveStatus", "visionStatus", "visionSources"].map(key =>
      client.invalidateQueries({ queryKey: [key] }))),
  });
  const preview = media.enabled && media.revision != null
    ? visionApi.latestUrl(media.source, String(media.revision)) : "";
  const Action = watch.isPending ? Loader2 : media.watching ? Square : Play;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-3 rounded-lg border border-border bg-secondary/50 p-2.5 text-xs text-muted">
      {preview && (preview !== failedUrl
        ? <img src={preview} alt={t("live.frameAlt", { uid })} loading="lazy" onError={() => setFailedUrl(preview)}
            className="block max-h-60 w-full min-w-0 max-w-md flex-[1_1_18rem] rounded-md object-contain" />
        : <p>{t("live.previewFailed")}</p>)}
      <div className="min-w-0 flex-[2_1_15rem] space-y-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="flex items-center gap-1.5 font-medium text-heading">
            <span className={`size-1.5 rounded-full ${media.watching ? "bg-ok" : "bg-muted"}`} />
            {t(!media.enabled ? "live.visionOff" : media.watching ? "live.visionActive" : "live.visionIdle")}
          </span>
          {media.frame_age != null && <span>{t("live.frameAgo", { age: ago(media.frame_age, i18n.language) })}</span>}
        </div>
        <code className="block break-all text-[11px]">{media.source}</code>
        <p className="flex items-center gap-1.5">
          <Ear size={13} className="shrink-0" />
          {media.listen_age != null ? t("live.listenAgo", { age: ago(media.listen_age, i18n.language) }) : t("live.listenIdle")}
        </p>
        {media.enabled && (
          <button type="button" disabled={watch.isPending}
            title={media.watching ? t("live.stopVision") : t("live.startVisionHint")}
            onClick={() => watch.mutate()}
            className="flex items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 py-1.5 text-foreground hover:bg-secondary disabled:opacity-60">
            <Action size={13} className={watch.isPending ? "animate-spin" : ""} />
            {t(media.watching ? "live.stopVision" : "live.startVision")}
          </button>
        )}
        {watch.isError && <p role="alert" className="text-danger">{apiErrorMessage(watch.error, t("live.opFailed"))}</p>}
        {media.errors.frame && <p className="text-warn">{media.errors.frame}</p>}
        {media.errors.listen && <p className="text-warn">{media.errors.listen}</p>}
      </div>
    </div>
  );
}
