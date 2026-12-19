import { useState } from "react";
import { useTranslation } from "react-i18next";
import { ArrowUpRight, SearchX } from "lucide-react";
import { PagedList } from "@/components/common/PagedList";
import type { ConfigMetaItem } from "@/lib/types";
import type { ConfigMatch, ConfigSectionNode } from "./configTree";
import { ConfigSection } from "./ConfigSection";

function groupMatches(matches: readonly ConfigMatch[]) {
  const groups = new Map<ConfigSectionNode, ConfigMetaItem[]>();
  for (const { section, item } of matches) {
    const items = groups.get(section) ?? [];
    items.push(item);
    groups.set(section, items);
  }
  return [...groups];
}

export function ConfigResults({ matches, onSelect, onOpenDetail }: {
  matches: ConfigMatch[];
  onSelect: (group: string) => void;
  onOpenDetail: (item: ConfigMetaItem) => void;
}) {
  const { t } = useTranslation("config");
  const [page, setPage] = useState(1);
  if (!matches.length) return <div role="status" className="flex flex-col items-center gap-3 py-14 text-sm text-muted">
    <SearchX size={24} />{t("noResult")}
  </div>;
  return <>
    <p role="status" className="text-sm text-muted">{t("searchResults", { count: matches.length })}</p>
    <PagedList items={matches} page={page} pageSize={30} onPage={setPage}>
      {(visible) => <div className="space-y-5">{groupMatches(visible).map(([section, items]) =>
        <section key={section.group} className="space-y-2">
          <button type="button" className="flex items-center gap-1.5 text-sm font-medium text-accent hover:underline"
            onClick={() => onSelect(section.group)}>
            {section.moduleLabel} / {section.label}<ArrowUpRight size={14} />
          </button>
          <ConfigSection items={items} expandAdvanced onOpenDetail={onOpenDetail} />
        </section>)}</div>}
    </PagedList>
  </>;
}
