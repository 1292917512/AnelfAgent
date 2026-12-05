import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Search, X } from "lucide-react";
import { Button, Input } from "@/components/ui";
import { cn } from "@/lib/utils";

export function ConversationSearch({ value, label, onSearch, className }: {
  value: string; label: string; onSearch: (keyword: string) => void; className?: string;
}) {
  const { t } = useTranslation("common");
  const [draft, setDraft] = useState(value);
  useEffect(() => { setDraft(value); }, [value]);
  return <form role="search" aria-label={label} className={cn("flex w-full min-w-0 gap-2 sm:max-w-md", className)}
    onSubmit={event => { event.preventDefault(); onSearch(draft.trim()); }}>
    <div className="relative min-w-0 flex-1">
      <Search size={15} aria-hidden className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
      <Input aria-label={label} placeholder={label} value={draft} maxLength={256} type="text" enterKeyHint="search"
        className="h-11 pl-9 pr-10 sm:h-10" onChange={event => setDraft(event.target.value)} />
      {(draft || value) && <button type="button" aria-label={t("clear")} className="absolute inset-y-0 right-0 grid w-10 place-items-center text-muted"
        onClick={() => { setDraft(""); onSearch(""); }}><X size={15} /></button>}
    </div>
    <Button type="submit" className="sm:h-10">{t("search")}</Button>
  </form>;
}
