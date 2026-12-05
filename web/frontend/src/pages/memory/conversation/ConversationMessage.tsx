import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Bot, MessagesSquare, Terminal, Trash2, UserRound } from "lucide-react";
import { Button } from "@/components/ui";
import { Markdown } from "@/pages/chat/render/Markdown";
import { MediaBubble } from "@/pages/chat/render/MediaBubble";
import type { ConvMessage } from "@/lib/types";
import { cn } from "@/lib/utils";

export function ConversationMessage({ message, clock, onDelete, onContext, selected, renderText }: {
  message: ConvMessage; clock: string; selected?: boolean; renderText?: (part: string) => ReactNode;
  onDelete?: (id: number) => void; onContext?: (id: number) => void;
}) {
  const { t } = useTranslation("memory");
  const { id, role, content, display_content, media } = message;
  const Icon = role === "user" ? UserRound : role === "assistant" ? Bot : Terminal;
  const body = display_content ?? content;
  return <article aria-current={selected ? "true" : undefined} className={cn("rounded-xl border border-border bg-card px-3 py-2 md:px-4", selected && "border-accent")}>
    <header className="flex items-center gap-2">
      <span className={cn("grid size-7 shrink-0 place-items-center rounded-lg",
        role === "user" ? "bg-accent-subtle text-accent" : "bg-secondary text-muted")}><Icon size={15} /></span>
      <span className="text-sm font-semibold text-heading">{t(`archive.roles.${role}`, { defaultValue: role })}</span>
      <time dateTime={new Date(message.ts_ns / 1e6).toISOString()} className="text-xs tabular-nums text-muted">{clock}</time>
      {onDelete && <Button size="icon" variant="ghost" className="ml-auto hover:text-danger" aria-label={t("archive.deleteMessage")}
        onClick={() => onDelete(id)}><Trash2 size={14} /></Button>}
    </header>
    <div className="min-w-0 pb-1 text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
      {body && <Markdown content={body} renderText={renderText} />}
      {media && <MediaBubble msg={{ role, content, ...media }} />}
      {display_content !== undefined && <details className="mt-2 text-xs text-muted">
        <summary className="w-fit cursor-pointer py-1">{t("archive.original")}</summary>
        <pre className="mt-1 whitespace-pre-wrap rounded-lg bg-elevated p-3 [overflow-wrap:anywhere]">{renderText ? renderText(content) : content}</pre>
      </details>}
    </div>
    {onContext && <Button size="sm" variant="ghost" className="text-accent" onClick={() => onContext(id)}>
      <MessagesSquare size={14} />{t("archive.context")}</Button>}
  </article>;
}
