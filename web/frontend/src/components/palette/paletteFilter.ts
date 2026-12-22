import { defaultFilter } from "cmdk";

const RANKED = "global-search";
export const MORE_CONFIG = "config-more";

export function resultKeywords(query: string) {
  return [RANKED, query];
}

/** 保留服务端顺序，让异步结果参与 cmdk 的选中、方向键和计数。 */
export const paletteFilter: typeof defaultFilter = (value, search, keywords) => {
  if (keywords?.length === 2 && keywords[0] === RANKED) return Number(keywords[1] === search.trim());
  if (value === MORE_CONFIG && !keywords?.length) return Number.MIN_VALUE;
  return defaultFilter(value, search, keywords);
};
