/** 保留 SQLite 整数的十进制精度，数字来源已丢失精度时不能用作定位。 */
export function memoryRecordId(value: unknown): string | undefined {
  if (typeof value !== "string" && !(typeof value === "number" && Number.isSafeInteger(value))) return;
  const id = String(value).replace(/^mem:/, "");
  if (/^[1-9]\d{0,18}$/.test(id) && (id.length < 19 || id <= "9223372036854775807")) return id;
}

export function eventNoteDate(path: string): string | undefined {
  return /^memory\/events\/(\d{4}-\d{2}-\d{2})\.md$/.exec(path)?.[1];
}

/** 便签使用受管索引键；普通文档与外部路径仅显示出处。 */
export function noteHref(path: string, line?: number): string | undefined {
  if (!path.startsWith("memory/") || !path.toLowerCase().endsWith(".md") || path.includes("\\")
    || path.split("/").some(part => !part || part === "." || part === "..")) return;
  const date = eventNoteDate(path);
  const params = new URLSearchParams(date ? { tab: "daily", date } : { tab: "notes", note: path });
  return `/memory?${params}${line && Number.isSafeInteger(line) && line > 0 ? `#L${line}` : ""}`;
}
