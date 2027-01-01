import { useState } from "react";
import { useTranslation } from "react-i18next";
import { FileWarning, Play, RotateCw } from "lucide-react";
import { useInViewport } from "@/lib/useInViewport";
import { Lightbox } from "./Lightbox";

export type MediaKind = "image" | "video" | "audio" | "voice";

interface MediaPreviewProps {
  kind: MediaKind;
  url: string;
  alt?: string;
  /** 相册中的图片预留固定比例，缩略图加载时保持阅读位置。 */
  thumbnail?: boolean;
  /** 用户已点击播放的媒体直接进入播放器。 */
  startPlaying?: boolean;
}

/** 加载失败兜底占位（裂图/失效 token 不再裸裂） */
function FailedPlaceholder({ label, onRetry }: { label: string; onRetry: () => void }) {
  const { t } = useTranslation("common");
  return (
    <div className="inline-flex max-w-full items-center gap-2 rounded-md border border-border bg-elevated px-2 py-1 text-xs text-muted">
      <FileWarning size={15} className="text-warn shrink-0" />
      <span>{label}</span>
      <button type="button" onClick={onRetry} title={t("retry")} aria-label={t("retry")} className="grid size-8 shrink-0 place-items-center rounded text-accent hover:bg-hover">
        <RotateCw size={14} />
      </button>
    </div>
  );
}

/**
 * 聊天和会话归档共用的媒体预览：
 * - 视口内才挂载媒体元素（IntersectionObserver，历史消息不并发请求）
 * - 图片：lazy + 点击灯箱 + onError 兜底
 * - 视频：封面占位（metadata 首帧）→ 点击切换播放 + onError 兜底
 * - 音频：controls + onError 兜底
 */
export function MediaPreview({ kind, url, alt, thumbnail, startPlaying = false }: MediaPreviewProps) {
  const { t } = useTranslation("chat");
  const { ref, inView } = useInViewport();
  const [lightboxSrc, setLightboxSrc] = useState<string | null>(null);
  const [videoOpen, setVideoOpen] = useState(startPlaying);
  const [failed, setFailed] = useState(false);

  if (!url) return null;

  if (failed) {
    const retry = <FailedPlaceholder label={t("mediaLoadFailed")} onRetry={() => setFailed(false)} />;
    return thumbnail ? <div className="grid aspect-[4/3] place-items-center rounded-lg bg-elevated">{retry}</div> : retry;
  }

  if (kind === "image") {
    return (
      <div ref={ref} className={thumbnail ? "aspect-[4/3] w-full overflow-hidden rounded-lg bg-elevated" : "min-h-[48px]"}>
        {inView && (
          <>
            <button type="button" onClick={() => setLightboxSrc(url)}
              aria-label={alt || t("imagePreview")}
              className={thumbnail ? "block size-full cursor-zoom-in" : "block max-w-full cursor-zoom-in sm:max-w-[min(20rem,100%)]"}>
              <img src={url} alt={alt || ""} loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(true)}
                className={thumbnail ? "size-full object-cover transition-opacity hover:opacity-90" : "max-w-full rounded-md transition-opacity hover:opacity-90"} />
            </button>
            {lightboxSrc && (
              <Lightbox src={lightboxSrc} alt={alt} onClose={() => setLightboxSrc(null)} />
            )}
          </>
        )}
      </div>
    );
  }

  if (kind === "video") {
    if (videoOpen) {
      return (
        <video
          controls
          autoPlay
          src={url}
          onError={() => setFailed(true)}
          aria-label={alt || t("playVideo")}
          className="max-w-full sm:max-w-[min(24rem,100%)] rounded-md"
        />
      );
    }
    return (
      <div ref={ref} className="min-h-[48px]">
        {inView && (
          <button
            type="button"
            aria-label={alt || t("playVideo")}
            onClick={() => setVideoOpen(true)}
            className="relative group max-w-full sm:max-w-[min(20rem,100%)] rounded-md overflow-hidden border border-border bg-elevated"
          >
            <video
              src={url}
              preload="metadata"
              muted
              onError={() => setFailed(true)}
              className="max-w-full rounded-md pointer-events-none"
            />
            <span className="absolute inset-0 flex items-center justify-center bg-black/30 group-hover:bg-black/45 transition-colors">
              <span className="w-11 h-11 rounded-full bg-black/60 flex items-center justify-center">
                <Play size={18} className="text-white ml-0.5" />
              </span>
            </span>
          </button>
        )}
      </div>
    );
  }

  // audio / voice
  return (
    <div ref={ref}>
      {inView ? (
        <audio controls autoPlay={startPlaying} preload="none" aria-label={alt || t("playAudio")} src={url} onError={() => setFailed(true)} className="w-[280px] max-w-full" />
      ) : (
        <div className="min-h-[32px]" />
      )}
    </div>
  );
}
