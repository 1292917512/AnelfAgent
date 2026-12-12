/** 展开只预览本地历史，恢复后才让消息重新进入上下文。 */
import { memo, useState } from "react";
import { useTranslation } from "react-i18next";
import { ChevronDown, ChevronUp, GitFork, RotateCcw } from "lucide-react";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/chat-store";
import type { ChatMessage, ConversationFold } from "@/lib/types";

export const FoldChip = memo(function FoldChip({
  fold,
  messages,
}: {
  fold: ConversationFold;
  messages: ChatMessage[];
}) {
  const { t } = useTranslation("chat");
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState(false);
  const unfoldFold = useChatStore((s) => s.unfoldFold);

  const onRestore = async () => {
    setBusy(true);
    try {
      await unfoldFold(fold.id);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex flex-col items-center gap-1.5" data-fold-id={fold.id} data-message-key={"fold-" + fold.id}>
      <div className="conversation-fold" data-expanded={expanded}>
        <GitFork size={15} className="shrink-0 text-accent" />
        <span className="shrink-0">{t("fold.foldedMessages", { count: fold.folded_count })}</span>
        {fold.summary && (
          <span className="conversation-fold-summary" title={fold.summary}>
            {fold.summary}
          </span>
        )}
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((v) => !v)}
          className="inline-flex items-center gap-1 text-accent hover:underline shrink-0"
        >
          {expanded ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
          {expanded ? t("fold.collapse") : t("fold.expand")}
        </button>
        <button
          type="button"
          onClick={() => void onRestore()}
          disabled={busy}
          className="inline-flex items-center gap-1 text-accent hover:underline disabled:opacity-50 shrink-0"
        >
          <RotateCcw size={13} />
          {t("fold.restore")}
        </button>
      </div>
      {expanded && (
        <div className="w-full min-w-0 space-y-1 border-l-2 border-border pl-3 text-muted">
          {messages.map((m, i) => (
            <div
              key={m.id ?? m.cid ?? i}
              className={cn(
                "text-xs leading-relaxed rounded px-2 py-1 wrap-anywhere",
                m.role === "user" ? "text-right" : "text-left",
              )}
            >
              <span className="text-muted">[{m.role}]</span>{" "}
              {m.content.length > 200 ? `${m.content.slice(0, 200)}…` : m.content}
            </div>
          ))}
        </div>
      )}
    </div>
  );
});
