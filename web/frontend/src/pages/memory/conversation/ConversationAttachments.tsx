import { useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { ExternalLink, FileText, Film, Folder, Image, Mic, Music, Play, ZoomIn } from "lucide-react";
import { Lightbox } from "@/pages/chat/render/Lightbox";
import { MediaPreview } from "@/pages/chat/render/MediaPreview";
import { cn } from "@/lib/utils";
import type { Attachment } from "./content";

const icons = { image: Image, voice: Mic, audio: Music, video: Film, file: FileText, dir: Folder };

export function ConversationAttachments({ items, renderText }: {
  items: Attachment[]; renderText?: (part: string) => ReactNode;
}) {
  const { t } = useTranslation("memory");
  const gallery = items.every(item => item.kind === "image");
  return <ul aria-label={t("archive.attachments")} className={cn("mt-2 grid gap-2",
    gallery ? "max-w-2xl grid-cols-[repeat(auto-fill,minmax(min(100%,14rem),1fr))]" : "max-w-md grid-cols-1")}>
    {items.map((item, index) => <li key={JSON.stringify([index, item.url, item.kind])} className="min-w-0">
      <AttachmentView item={item} number={items.length > 1 ? index + 1 : undefined} renderText={renderText} />
    </li>)}
  </ul>;
}

function AttachmentView({ item, number, renderText }: {
  item: Attachment; number?: number; renderText?: (part: string) => ReactNode;
}) {
  const { t } = useTranslation("memory");
  const [opened, setOpened] = useState(false);
  const { kind, url, name, host, duration, status } = item;
  const Icon = icons[kind];
  const label = t(`archive.media.${kind}`) + (number ? ` ${number}` : "");
  const description = name || label;
  const statusLabel = status ? t(`archive.status.${status}`) : !url
    ? t(item.source === "未下载" ? "archive.status.missing" : "archive.status.unavailable") : "";
  const details = [name && label, duration, host, statusLabel].filter(Boolean).join(" · ");
  const preview = !!url && kind !== "file" && kind !== "dir";
  const content = <>
    <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-accent-subtle text-accent"><Icon size={17} /></span>
    <span className="min-w-0 flex-1">
      <bdi className="block truncate text-sm font-medium text-heading" title={description}>{renderText ? renderText(description) : description}</bdi>
      {details && <span className="block truncate text-xs text-muted" title={details}>{renderText ? renderText(details) : details}</span>}
    </span>
  </>;
  const style = "flex min-w-0 flex-1 items-center gap-2 rounded-lg p-2 text-left";
  const action = cn(style, "text-accent hover:bg-hover focus-visible:bg-hover");

  if (kind === "image" && url && !host && !status) {
    return <MediaPreview kind="image" thumbnail url={url} alt={t("archive.previewMedia", { label: description })} />;
  }
  return <div className="min-w-0 rounded-lg border border-border bg-elevated">
    <div className="flex min-w-0 items-center">
      {url && kind === "file" ? <a href={url} target="_blank" rel="noreferrer noopener" className={action}
        aria-label={t("archive.openFile", { label: description })}>
        {content}<ExternalLink size={15} className="shrink-0" />
      </a> : preview && (!opened || kind === "image") ? <button type="button" className={action}
        onClick={() => setOpened(true)} aria-label={t("archive.previewMedia", { label: description })}>
        {content}{kind === "image" ? <ZoomIn size={16} className="shrink-0" /> : <Play size={15} className="shrink-0" />}
      </button> : <div className={style}>{content}</div>}
      {preview && host && <a href={url} target="_blank" rel="noreferrer noopener" title={t("archive.source")}
        aria-label={`${t("archive.source")} · ${label}`} className="mr-1 grid size-8 shrink-0 place-items-center rounded-md text-muted hover:bg-hover hover:text-accent">
        <ExternalLink size={14} />
      </a>}
    </div>
    {opened && url && (kind === "image" ? <Lightbox src={url} alt={description} onClose={() => setOpened(false)} />
      : (kind === "audio" || kind === "voice" || kind === "video") && <div className="px-2 pb-2">
        <MediaPreview kind={kind} url={url} alt={description} startPlaying />
      </div>)}
  </div>;
}
