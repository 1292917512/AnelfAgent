import type { MemorySearchHit } from "./types";

/** 保留 SQLite 整数的十进制精度，数字来源已丢失精度时不能用作定位。 */
export function memoryRecordId(value: unknown): string | undefined {
  if (typeof value !== "string" && !(typeof value === "number" && Number.isSafeInteger(value))) return;
  const id = String(value).replace(/^mem:/, "");
  if (/^[1-9]\d{0,18}$/.test(id) && (id.length < 19 || id <= "9223372036854775807")) return id;
}

export function eventNoteDate(path: string): string | undefined {
  return /^memory\/events\/(\d{4}-\d{2}-\d{2})\.md$/.exec(path)?.[1];
}

/** 仅已核实的主库引用和受管便签可直达原文。 */
export function memorySearchTarget(hit: MemorySearchHit) {
  if (hit.source === "file" && hit.path) {
    const label = hit.start_line ? `${hit.path}:${hit.start_line}` : hit.path;
    return { label, href: noteHref(hit.path, hit.start_line) };
  }
  if ((hit.source === "memory" || hit.source === "cognee_chunk") && hit.reference?.startsWith("mem:")) {
    return { label: hit.reference, href: memoryReferenceHref(hit.reference) };
  }
  return { label: hit.id };
}

/** 已有原文优先进入专用阅读页，其他原生引用沿只读导航查询。 */
export function memoryReferenceHref(reference: string): string | undefined {
  if (reference.startsWith("./")) {
    try {
      const path = decodeURIComponent(reference.slice(2));
      if (!path || path.includes("\\") || path.split("/").some(part => !part || part.startsWith("."))) return;
      reference = "anelf-ref:file/workspace/" + encodeURIComponent(path);
    } catch { return; }
  }
  if (reference.startsWith("mem:")) {
    const id = memoryRecordId(reference);
    return id ? `/memory?tab=ltm&memory=${id}` : undefined;
  }
  if (reference.length > 1024 || !/^anelf-ref:[a-z_]+\/[^\s<>]+$/.test(reference)) return;
  if (reference.startsWith("anelf-ref:note/")) {
    const encoded = reference.slice("anelf-ref:note/".length);
    if (encoded.includes("/")) return;
    try { return noteHref(decodeURIComponent(encoded)); } catch { return; }
  }
  return `/memory?${new URLSearchParams({ tab: "ltm", reference })}`;
}

export function memoryTagHref(tag: string): string | undefined {
  try { return memoryReferenceHref(`anelf-ref:tag/${encodeURIComponent(tag)}`); } catch { return; }
}

/** 便签使用受管索引键；普通文档与外部路径仅显示出处。 */
export function noteHref(path: string, line?: number): string | undefined {
  if (!path.startsWith("memory/") || !path.toLowerCase().endsWith(".md") || path.includes("\\")
    || path.split("/").some(part => !part || part === "." || part === "..")) return;
  const date = eventNoteDate(path);
  const params = new URLSearchParams(date ? { tab: "daily", date } : { tab: "notes", note: path });
  return `/memory?${params}${line && Number.isSafeInteger(line) && line > 0 ? `#L${line}` : ""}`;
}
