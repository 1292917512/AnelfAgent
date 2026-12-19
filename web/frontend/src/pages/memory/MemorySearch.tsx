import { useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/Button";

export function MemorySearch({ query, onSearch }: { query: string; onSearch: (query: string) => void }) {
  const { t } = useTranslation("memory");
  const [draft, setDraft] = useState(query);
  const composing = useRef(false);
  const input = useRef<HTMLInputElement>(null);

  function update(value: string) {
    setDraft(value);
    if (!composing.current && !value && query) onSearch("");
  }

  return (
    <form role="search" className="mb-3 flex items-center gap-2"
      onSubmit={event => {
        event.preventDefault();
        if (!composing.current) onSearch(draft.trim());
      }}>
      <div className="relative min-w-0 flex-1">
        <input ref={input} value={draft} placeholder={t("searchMemory")} aria-label={t("searchAll")} enterKeyHint="search"
          onChange={event => update(event.currentTarget.value)}
          onCompositionStart={() => { composing.current = true; }}
          onCompositionEnd={event => { composing.current = false; update(event.currentTarget.value); }}
          onKeyDown={event => {
            if (event.key === "Enter" && (event.nativeEvent.isComposing || composing.current)) event.preventDefault();
          }}
          className="form-control h-10 w-full pl-3 pr-10" />
        {draft && <button type="button" aria-label={t("clearSearch")} onClick={() => { update(""); input.current?.focus(); }}
          className="absolute right-0 top-0 grid size-10 place-items-center text-muted hover:text-foreground">
          <X size={16} />
        </button>}
      </div>
      <Button type="submit" className="h-10" disabled={!draft.trim()} aria-label={t("searchAll")}>
        <Search size={16} /><span className="hidden sm:inline">{t("searchAll")}</span>
      </Button>
    </form>
  );
}
