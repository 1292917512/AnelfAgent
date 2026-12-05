import type { ReactNode } from "react";

/** 仅标记字面命中，原始文本由 React 转义。 */
export function highlightText(text: string, keyword: string): ReactNode {
  if (!keyword || !text) return text;
  const haystack = text.toLowerCase();
  const needle = keyword.toLowerCase();
  const parts: ReactNode[] = [];
  let offset = 0;
  for (let match = haystack.indexOf(needle); match !== -1; match = haystack.indexOf(needle, offset)) {
    parts.push(text.slice(offset, match));
    offset = match + needle.length;
    parts.push(<mark key={match} className="rounded-sm bg-warn-subtle text-heading">{text.slice(match, offset)}</mark>);
  }
  return <>{parts}{text.slice(offset)}</>;
}
