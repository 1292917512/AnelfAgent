import { useLayoutEffect, useRef } from "react";
import { FileText, Loader2 } from "lucide-react";
import { apiErrorMessage } from "@/lib/api/client";
import { useTranslation } from "react-i18next";
import type { WorkspaceSearchHit } from "@/lib/types";
import { cn } from "@/lib/utils";

export function MentionPanel({
  id,
  query,
  error,
  items,
  loading,
  activeIndex,
  onPick,
  onHover,
}: {
  id: string;
  query: string;
  error: unknown;
  items: WorkspaceSearchHit[];
  loading: boolean;
  activeIndex: number;
  onPick: (hit: WorkspaceSearchHit) => void;
  onHover: (index: number) => void;
}) {
  const { t } = useTranslation("chat");
  const active = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    active.current?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, items]);

  return (
    <div
      id={id}
      role="listbox"
      aria-label={t("mention.label")}
      aria-busy={loading}
      className="absolute bottom-full left-0 z-30 mb-1 max-h-[min(16rem,40dvh)] w-full max-w-sm overflow-y-auto overscroll-contain rounded-xl border border-border bg-card shadow-lg"
    >
      {loading ? (
        <div role="status" className="flex items-center gap-2 px-3 py-2.5 text-xs text-muted">
          <Loader2 size={13} className="animate-spin" />
          {t("mention.searching")}
        </div>
      ) : error ? (
        <div role="alert" className="break-words px-3 py-2.5 text-xs text-danger">{apiErrorMessage(error, t("common:requestFailed"))}</div>
      ) : items.length === 0 ? (
        <div role="status" className="px-3 py-2.5 text-xs text-muted">{t(query ? "mention.empty" : "mention.hint")}</div>
      ) : (
        items.map((hit, i) => (
          <button
            key={`${hit.path}-${i}`}
            id={`${id}-${i}`}
            ref={i === activeIndex ? active : null}
            tabIndex={-1}
            type="button"
            role="option"
            aria-selected={i === activeIndex}
            onMouseDown={e => e.preventDefault()}
            onClick={() => onPick(hit)}
            onMouseMove={() => onHover(i)}
            className={cn(
              "flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left transition-colors",
              i === activeIndex ? "bg-accent-subtle text-accent" : "text-foreground hover:bg-hover",
            )}
          >
            <FileText size={13} className="shrink-0 text-muted" />
            <span className="min-w-0 flex-1 truncate font-mono text-xs" title={hit.path}>
              {hit.path}
            </span>
            {hit.match === "content" && hit.snippet ? (
              <span className="shrink-0 max-w-[40%] truncate text-[10px] text-muted">
                {hit.snippet}
              </span>
            ) : null}
          </button>
        ))
      )}
    </div>
  );
}
