import { useId, useMemo, useState, type KeyboardEvent, type RefObject } from "react";
import { fileReferenceMarkdown } from "@/lib/file-reference";
import type { WorkspaceSearchHit } from "@/lib/types";
import { useWorkspaceSearch } from "../useWorkspaceSearch";

function detectMention(text: string, cursor: number) {
  if (cursor <= 0 || cursor > text.length || /\s/.test(text.charAt(cursor - 1))) return null;
  const start = text.lastIndexOf("@", cursor - 1);
  if (start < 0 || (start > 0 && !/\s/.test(text.charAt(start - 1)))) return null;
  const query = text.slice(start + 1, cursor);
  return /\s/.test(query) ? null : { query, start };
}

export function useMention(
  chatId: string, input: string, setInput: (value: string) => void, ref: RefObject<HTMLTextAreaElement | null>,
) {
  const id = useId();
  const [caret, setCaret] = useState({ chatId, offset: 0, index: 0, dismissed: false });
  const cursor = caret.chatId === chatId && !caret.dismissed ? caret.offset : 0;
  const mention = useMemo(() => detectMention(input, cursor), [input, cursor]);
  const { hits: items = [], waiting, error } = useWorkspaceSearch(mention?.query ?? "", "workspace", 200);
  const activeIndex = caret.index < items.length ? caret.index : 0;
  const selected = items[activeIndex];

  function setIndex(index: number) {
    if (index !== caret.index) setCaret({ ...caret, index });
  }

  function trackSelection(element: HTMLTextAreaElement, edited = false) {
    const offset = element.selectionStart === element.selectionEnd ? element.selectionStart : 0;
    // 部分浏览器在方向键或 Escape 后重复触发相同光标位置的 select。
    setCaret(current => !edited && current.chatId === chatId && current.offset === offset
      ? current : { chatId, offset, index: 0, dismissed: false });
  }

  function pick(hit: WorkspaceSearchHit) {
    if (!mention) return;
    const link = fileReferenceMarkdown({ path: hit.path, root: "workspace", isDir: false }, hit.name);
    const next = input.slice(0, mention.start) + link + input.slice(cursor);
    const pos = mention.start + link.length;
    setInput(next);
    setCaret({ ...caret, offset: pos, dismissed: true });
    requestAnimationFrame(() => {
      const element = ref.current;
      if (!element || element.value !== next) return;
      element.focus();
      element.setSelectionRange(pos, pos);
    });
  }

  function handleKey(event: KeyboardEvent) {
    if (!mention) return false;
    const { key } = event;
    if (key === "Escape") {
      setCaret({ ...caret, dismissed: true });
      event.stopPropagation();
    } else if (selected && (key === "ArrowDown" || key === "ArrowUp")) {
      setIndex((activeIndex + (key === "ArrowDown" ? 1 : -1) + items.length) % items.length);
    } else if (selected && (key === "Tab" || key === "Enter") && !event.shiftKey) {
      pick(selected);
    } else if (!waiting || key !== "Enter" || event.shiftKey) {
      return false;
    }
    event.preventDefault();
    return true;
  }

  return {
    panel: mention && { id, query: mention.query, items, loading: waiting, error, activeIndex, onPick: pick, onHover: setIndex },
    controls: mention && { "aria-controls": id, "aria-activedescendant": selected ? `${id}-${activeIndex}` : undefined },
    handleKey,
    trackSelection,
  };
}
