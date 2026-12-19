import { useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { useTranslation } from "react-i18next";

/** 在输入框内同步编辑，候选词确认后再发布给配置检索和路由。 */
export function ConfigSearchInput({ initialQuery, onSearch }: { initialQuery: string; onSearch: (query: string) => void }) {
  const { t } = useTranslation("config");
  const [draft, setDraft] = useState(initialQuery);
  const composing = useRef(false);
  const published = useRef(initialQuery);
  const input = useRef<HTMLInputElement>(null);

  function update(value: string) {
    setDraft(value);
    if (composing.current || published.current === value) return;
    published.current = value;
    onSearch(value);
  }

  return <div className="relative min-w-0 flex-1">
    <Search size={15} aria-hidden="true" className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
    <input ref={input} type="text" value={draft} aria-label={t("searchPlaceholder")} placeholder={t("searchHint")}
      onChange={event => update(event.currentTarget.value)}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={event => { composing.current = false; update(event.currentTarget.value); }}
      className="h-11 w-full bg-card border border-border rounded-xl pl-10 pr-11 text-sm text-foreground outline-none focus:border-ring focus:ring-2 focus:ring-accent/15 placeholder:text-muted" />
    {draft !== "" && <button type="button" aria-label={t("common:clear")}
      onClick={() => { composing.current = false; update(""); input.current?.focus(); }}
      className="absolute right-0 top-0 grid h-11 w-11 place-items-center text-muted hover:text-foreground">
      <X size={15} />
    </button>}
  </div>;
}
