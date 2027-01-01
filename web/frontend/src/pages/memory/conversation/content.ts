import { mediaSource } from "@/lib/media-source";
import { parseMessageTags, type MessageTag } from "@/lib/message-tags";
import type { ConvMessage, MessageMedia } from "@/lib/types";

type MediaType = MessageMedia["media_type"];
export type AttachmentKind = MediaType | "dir";
export interface Attachment {
  kind: AttachmentKind;
  source: string;
  url?: string;
  host?: string;
  name?: string;
  duration?: string;
  status?: "failed" | "pending" | "too_large";
}

function mediaType(value: string): value is MediaType {
  return value === "image" || value === "voice" || value === "audio" || value === "video" || value === "file";
}

function fileName(source: string): string | undefined {
  if (!source || source === "未下载" || /^(?![a-z]:[\\/])[a-z][a-z0-9+.-]*:|^\/\//i.test(source)) return;
  const name = source.split(/[\\/]/).filter(Boolean).pop();
  try { return name && decodeURIComponent(name); } catch { return name; }
}

const metadata = new Set(["media_status", "media_duration", "media_file_id", "media_group", "media_hint"]);
type Part = { start: number; end: number; attachment: Attachment; reference: boolean };

function attachmentParts(text: string): Part[] {
  const tags = parseMessageTags(text);
  const parts: Part[] = [];
  for (let i = 0; i < tags.length; i++) {
    const tag = tags[i]!;
    const next = tags[i + 1];
    let kind: string, source: string;
    const reference = tag.key === "file" || tag.key === "dir";
    if (reference) {
      const previous = parts[parts.length - 1];
      if (tag.start && text[tag.start - 1] !== "\n" && !(previous?.reference && !text.slice(previous.end, tag.start).trim())) continue;
      kind = tag.key;
      source = tag.value;
    } else if (tag.key === "media_type" && next?.key === "media_path" && next.start === tag.end) {
      kind = tag.value;
      source = next.value;
      i++;
    } else if (tag.key === "media_file" && tag.value.includes(":")) {
      const colon = tag.value.indexOf(":");
      kind = tag.value.slice(0, colon);
      source = tag.value.slice(colon + 1);
    } else continue;
    if ((!mediaType(kind) && !(reference && kind === "dir")) || !source) continue;
    const attachment: Attachment = { kind, source, name: fileName(source) };
    let end = tags[i]!.end;
    while (!reference && tags[i + 1]?.start === end && metadata.has(tags[i + 1]!.key)) {
      const { key, value, end: last } = tags[++i]!;
      if (key === "media_duration" && /^\d+(?:\.\d+)?s$/.test(value)) attachment.duration = value;
      if (key === "media_status" && (value === "failed" || value === "pending" || value === "too_large")) attachment.status = value;
      if (key === "media_hint" && !attachment.name) {
        const hint = value.split(" · ", 1)[0];
        if (hint && /\.[\p{L}\d]{1,12}$/u.test(hint)) attachment.name = fileName(hint);
      }
      end = last;
    }
    parts.push({ start: tag.start, end, attachment, reference });
  }
  return parts;
}

/** 持久化的附件列表位于正文末尾。未闭合、嵌在正文或代码中的标签继续交给 Markdown。 */
function splitAttachments(text: string): { text: string; attachments: Attachment[] } {
  const plain = { text, attachments: [] };
  if (!/\[(?:media_type|media_file|file|dir):/.test(text)) return plain;
  const parts = attachmentParts(text);
  let start = text.length;
  let first = parts.length;
  while (first > 0) {
    const part = parts[first - 1]!;
    if (text.slice(part.end, start).trim()) break;
    start = part.start;
    first--;
  }
  if (first === parts.length || (start && !/\s/.test(text[start - 1]!))) return plain;
  const before = text.slice(0, start);
  const line = before.slice(before.lastIndexOf("\n") + 1);
  if (/^(?: {4}|\t)/.test(line)) return plain;
  if (/^ {0,3}(?:~~~|```)/m.test(before)) {
    let fence = "";
    for (const match of before.matchAll(/^ {0,3}(~{3,}|`{3,})(.*)$/gm)) {
      if (!fence) fence = match[1]!;
      else if (match[1]!.startsWith(fence) && !match[2]!.trim()) fence = "";
    }
    if (fence) return plain;
  }
  const tail = parts.slice(first);
  const media = new Set(tail.filter(p => !p.reference).map(p => p.attachment.source));
  const attachments = tail.filter(p => !p.reference || !media.has(p.attachment.source)).map(p => p.attachment);
  return { text: before.replace(/[ \t]*\r?\n$/, ""), attachments };
}

function headerTags(message: ConvMessage): Map<string, string> {
  const header = new Map<string, string>();
  if (message.display_content === undefined || !message.content.startsWith("[")) return header;
  let offset = 0;
  for (const tag of parseMessageTags(message.content.split("\n", 1)[0]!)) {
    if (tag.start !== offset) break;
    if (!header.has(tag.key)) header.set(tag.key, tag.value);
    offset = tag.end;
  }
  return header;
}

/** 仅使用本次加载的同一会话记录。重名、改名和跨频道的提及保留 ID。 */
export function participantNames(messages: ConvMessage[]): ReadonlyMap<string, string> | undefined {
  if (!messages.some(message => message.content.includes("[at_uid:"))) return;
  const names = new Map<string, string>();
  const owners = new Map<string, string>();
  let channel: string | undefined;
  for (const message of messages) {
    if (message.role !== "user") continue;
    const header = headerTags(message);
    const origin = header.get("channel");
    if (origin && channel && origin !== channel) return;
    channel ??= origin;
    const uid = header.get("uid");
    const name = header.get("name") || header.get("nickname");
    if (!uid || !name || name === uid) continue;
    if (!names.has(uid)) names.set(uid, name);
    else if (names.get(uid) !== name) names.set(uid, "");
    if (!owners.has(name)) owners.set(name, uid);
    else if (owners.get(name) !== uid) owners.set(name, "");
  }
  for (const [uid, name] of names) if (owners.get(name) !== uid) names.delete(uid);
  return names;
}

export function conversationContent(message: ConvMessage) {
  const header = headerTags(message);
  let body = message.display_content ?? message.content;
  if (header.size) body = body.replace(/^\r?\n/, "");
  const reply = header.has("reply_to") ? /^引用内容：([^\n]+)(?:\n|$)/.exec(body) : null;
  if (reply) body = body.slice(reply[0].length);
  const { text, attachments } = splitAttachments(body);
  for (const attachment of attachments) {
    if (attachment.kind === "dir") continue;
    const upload = message.uploads?.[attachment.source];
    if (upload?.caption) attachment.name = upload.caption;
    Object.assign(attachment, mediaSource(upload?.url ?? attachment.source));
  }
  const media = message.media;
  if (media && mediaType(media.media_type) && !attachments.some(a =>
    a.kind === media.media_type && (a.source === media.url || a.url === media.url))) {
    attachments.push({ kind: media.media_type, source: media.url, name: fileName(media.url), ...mediaSource(media.url) });
  }
  const displayed = media && /^(?:\[(?:媒体|图片|语音|文件)\])?$/.test(text.trim()) ? media.caption || "" : text;
  const inline = hasReferences(displayed);
  return {
    header, text: displayed, quote: reply?.[1], attachments, inline,
    hasOriginal: displayed !== message.content || !!attachments.length || inline,
  };
}

const hasReferences = (text: string) => /\[(?:at_uid|file|dir):/.test(text);

export function inlineReferences(text: string): MessageTag[] {
  if (!hasReferences(text)) return [];
  return parseMessageTags(text).filter(tag => !!tag.value && (tag.key === "at_uid" || tag.key === "file" || tag.key === "dir"));
}

/** 目录和引用只有截断的纯文本摘录。保留附件类型，省略地址、下载提示及不完整的末尾字段。 */
export function conversationPreview(text: string, label: (kind: AttachmentKind) => string): string {
  if (!text || !text.includes("[")) return text;
  let offset = 0;
  let preview = "";
  for (const tag of parseMessageTags(text)) {
    preview += text.slice(offset, tag.start);
    if (tag.key === "media_type" || tag.key === "media_file") {
      const kind = tag.value.split(":", 1)[0]!;
      preview += "〔" + label(mediaType(kind) ? kind : "file") + "〕";
    } else if (tag.key === "at_uid") preview += "@" + tag.value;
    else if (tag.key === "dir" || tag.key === "file") preview += fileName(tag.value) || label(tag.key);
    else if (tag.key !== "media_path" && !metadata.has(tag.key)) preview += text.slice(tag.start, tag.end);
    offset = tag.end;
  }
  return (preview + text.slice(offset).replace(/\[(?:media_\w*|message_id|session_id|group_id|uid|file|dir):[^\]\n]*$/, "")).trim();
}
