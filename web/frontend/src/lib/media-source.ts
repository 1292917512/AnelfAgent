/** 正文中的路径不等同于浏览器地址。只接收上传接口的单层文件名和显式 HTTP(S) 地址。 */
export function mediaSource(source: string): { url?: string; host?: string } {
  if (typeof source !== "string" || !source || /[\\\p{Cc}]/u.test(source)) return {};
  try {
    const upload = /^\/api\/chat\/files\/(?:image|audio|video|file)\/([^/?#]+)$/.exec(source);
    if (upload) {
      const name = decodeURIComponent(upload[1]!);
      if (!name.includes("..") && name !== "." && !/[/\\\p{Cc}]/u.test(name)) return { url: source };
    }
    if (/^https?:\/\/[^/\s]/i.test(source)) {
      const url = new URL(source);
      if (!url.username && !url.password) return { url: source, host: url.host };
    }
  } catch { /* 非法或不完整地址仍可在原始记录中核对。 */ }
  return {};
}
