import { Fragment, memo, useCallback, useId, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { Bot, CodeXml, CornerDownRight, MessagesSquare, Terminal, Trash2, UserRound } from "lucide-react";
import { Button } from "@/components/ui";
import { highlightText } from "@/components/common/highlightText";
import { Markdown } from "@/pages/chat/render/Markdown";
import type { ConvMessage } from "@/lib/types";
import { cn } from "@/lib/utils";
import { conversationContent, conversationPreview, inlineReferences } from "./content";
import { ConversationAttachments } from "./ConversationAttachments";

function revealOriginal(element: HTMLPreElement | null) {
  element?.scrollIntoView({ block: "nearest" });
  element?.querySelector("mark")?.scrollIntoView({ block: "nearest" });
}

function revealSelection(element: HTMLElement | null) {
  element?.scrollIntoView({ block: "center" });
}

function renderInline(part: string, keyword: string, participants?: ReadonlyMap<string, string>) {
  const tags = inlineReferences(part);
  if (!tags.length) return highlightText(part, keyword);
  return <>{tags.map((tag, index) => <Fragment key={tag.start}>
    {highlightText(part.slice(tags[index - 1]?.end ?? 0, tag.start), keyword)}
    {tag.key === "at_uid" ? <bdi title={tag.value} className="rounded bg-accent-subtle px-1 text-accent">
      @{highlightText(keyword && tag.value.toLowerCase().includes(keyword.toLowerCase()) ? tag.value : participants?.get(tag.value) || tag.value, keyword)}
    </bdi>
      : <code>{highlightText(tag.value, keyword)}</code>}
  </Fragment>)}{highlightText(part.slice(tags[tags.length - 1]!.end), keyword)}</>;
}

export const ConversationMessage = memo(function ConversationMessage({ message, clock, onDelete, onContext, selected, keyword = "", participants }: {
  message: ConvMessage; clock: string; selected?: boolean; keyword?: string; participants?: ReadonlyMap<string, string>;
  onDelete?: (id: number) => void; onContext?: (id: number) => void;
}) {
  const { t } = useTranslation("memory");
  const { id, role, content } = message;
  const { header, quote, text, attachments, inline, hasOriginal } = useMemo(() => conversationContent(message), [message]);
  const [expanded, setExpanded] = useState(false);
  const originalId = useId();
  const renderText = useCallback((part: string) => renderInline(part, keyword, participants), [keyword, participants]);
  const mark = (part: string) => highlightText(part, keyword);
  const user = role === "user";
  const Icon = user ? UserRound : role === "assistant" ? Bot : Terminal;
  const uid = user ? header.get("uid") : undefined;
  const name = uid && (header.get("name") || header.get("nickname") || uid);
  const kind = header.get("kind");
  const revision = header.get("revision");
  const badges = [
    (kind === "notification" || kind === "event" || kind === "system") && t(`archive.kind.${kind}`),
    (revision === "edit" || revision === "recall" || revision === "attachment") && t(`archive.revision.${revision}`),
    header.get("to_me") === "1" && t("archive.directed"),
    message.cancelled && t("archive.cancelled"),
  ].filter(Boolean);
  const matchInOriginal = keyword && content.toLowerCase().includes(keyword.toLowerCase()) &&
    ![text, quote, name].some(value => value?.toLowerCase().includes(keyword.toLowerCase()));
  return <article ref={selected ? revealSelection : undefined} aria-current={selected ? "true" : undefined} className={cn(
    "group/record grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-2.5 rounded-lg px-2 py-1.5 hover:bg-elevated/60 sm:gap-x-3 sm:px-3",
    selected && "bg-accent-subtle ring-1 ring-inset ring-accent/60")}>
    <span aria-hidden className={cn("mt-2 grid size-7 place-items-center rounded-full text-xs font-semibold md:mt-0.5",
      user ? "bg-accent-subtle text-accent" : role === "assistant" ? "bg-ok-subtle text-ok" : "bg-secondary text-muted")}>
      {name && name !== uid ? Array.from(name)[0] : <Icon size={15} />}
    </span>
    <div className="min-w-0 text-sm leading-relaxed text-foreground [overflow-wrap:anywhere] [&_.markdown-content>p:first-child]:mt-0">
      <header className="flex min-h-8 items-center gap-1.5 sm:gap-2">
        <bdi title={name && name !== uid ? `${name} · ${uid}` : name} className="min-w-0 truncate font-semibold text-heading">
          {name ? mark(name) : t(`archive.roles.${role}`, { defaultValue: role })}
        </bdi>
        <time dateTime={new Date(message.ts_ns / 1e6).toISOString()} className="shrink-0 text-xs tabular-nums text-muted">{clock}</time>
        <div className={cn("ml-auto flex shrink-0 items-center", !expanded && !matchInOriginal &&
          "md:opacity-0 md:group-hover/record:opacity-100 md:group-focus-within/record:opacity-100")}>
          {hasOriginal && <Button size="sm" variant="ghost" aria-label={t("archive.original")} title={t("archive.original")}
            aria-expanded={expanded} aria-controls={originalId} onClick={() => setExpanded(!expanded)}
            className={cn("min-w-8 justify-center px-1.5", expanded && "bg-secondary text-heading", matchInOriginal && "text-accent")}>
            <CodeXml size={15} /><span className={matchInOriginal ? "max-sm:max-w-16" : "hidden sm:inline"}>{t(matchInOriginal ? "archive.originalMatch" : "archive.original")}</span>
          </Button>}
          {onDelete && <Button size="icon" variant="ghost" className="hover:text-danger" title={t("archive.deleteMessage")}
            onClick={() => onDelete(id)}><Trash2 size={14} /></Button>}
        </div>
      </header>
      {!!badges.length && <div className="my-1 flex flex-wrap gap-1">{badges.map(label =>
        <span key={String(label)} className="rounded bg-secondary px-1.5 py-0.5 text-xs text-muted">{label}</span>)}</div>}
      {header.has("reply_to") && <blockquote className="my-1 flex items-start gap-1.5 rounded-r-md border-l-2 border-accent/60 bg-elevated px-2 py-1 text-xs leading-5 text-muted">
        <CornerDownRight size={13} className="mt-1 shrink-0" /><span>{quote ? mark(conversationPreview(quote, type => t("archive.media." + type))) : t("archive.reply")}</span>
      </blockquote>}
      {text.trim() ? <Markdown content={text} deferExternalMedia renderText={keyword || inline ? renderText : undefined} />
        : !attachments.length && !quote && !badges.length && <p className="text-xs text-muted">{t("archive.emptyContent")}</p>}
      {!!attachments.length && <ConversationAttachments items={attachments} renderText={keyword ? mark : undefined} />}
      {hasOriginal && <div hidden={!expanded} id={originalId}>
        {expanded && <pre ref={revealOriginal} tabIndex={0} className="my-2 max-h-64 scroll-my-2 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-elevated p-3 text-xs leading-5 text-muted [overflow-wrap:anywhere]">{mark(content)}</pre>}
      </div>}
      {onContext && <Button size="sm" variant="ghost" className="mt-1 px-1 text-accent" onClick={() => onContext(id)}>
        <MessagesSquare size={14} />{t("archive.context")}</Button>}
    </div>
  </article>;
});
