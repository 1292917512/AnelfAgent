import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Command, defaultFilter } from "cmdk";
import { ChevronDown, SlidersHorizontal } from "lucide-react";
import { useTranslation } from "react-i18next";
import { configHref } from "@/lib/config-navigation";
import { configMetaQuery } from "@/lib/config-queries";
import { groupCls, itemCls } from "./paletteStyles";
import { MORE_CONFIG } from "./paletteFilter";

const PAGE_SIZE = 24;

interface ConfigProps {
  open: boolean;
  query: string;
  onGo: (path: string) => void;
}

/** 所有字段都参与 cmdk 匹配，只有当前批次注册成可交互的选项。 */
export function PaletteConfig({ open, query, onGo }: ConfigProps) {
  const { t } = useTranslation("palette");
  const { data } = useQuery({ ...configMetaQuery, staleTime: 60_000, enabled: open });
  const [expanded, setExpanded] = useState({ query: "", limit: PAGE_SIZE });
  const limit = expanded.query === query ? expanded.limit : PAGE_SIZE;
  const fields = useMemo(() => (data?.groups ?? []).flatMap(group => group.items.map(({ key, description }) => ({
    key, description, value: `${description} ${key}`.trim(), keywords: [key],
  }))), [data]);
  const matches = useMemo(() => {
    if (!query.trim()) return [];
    return fields.flatMap(field => {
      const score = defaultFilter(field.value, query, field.keywords);
      return score > 0 ? [{ field, score }] : [];
    }).sort((a, b) => b.score - a.score);
  }, [fields, query]);

  if (!matches.length) return null;
  return <Command.Group heading={t("group_config")} className={groupCls}>
    {matches.slice(0, limit).map(({ field }) => (
      <Command.Item key={field.key} value={field.value} keywords={field.keywords} className={itemCls}
        onSelect={() => onGo(configHref({ key: field.key }))}>
        <SlidersHorizontal size={15} className="shrink-0 text-muted" />
        <span className="min-w-0 truncate">{field.description}</span>
        <span className="ml-auto max-w-[55%] truncate font-mono text-[11px] text-muted" title={field.key}>
          {field.key}
        </span>
      </Command.Item>
    ))}
    {matches.length > limit && (
      <Command.Item value={MORE_CONFIG} className={itemCls}
        onMouseDown={event => event.preventDefault()}
        onSelect={() => setExpanded({ query, limit: limit + PAGE_SIZE })}>
        <ChevronDown size={15} />
        {t("moreConfig")}
        <span className="ml-auto text-xs tabular-nums text-muted">{limit} / {matches.length}</span>
      </Command.Item>
    )}
  </Command.Group>;
}
