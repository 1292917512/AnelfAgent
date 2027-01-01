import { chatApi } from "@/lib/api";
import { replaceEqualDeep } from "@tanstack/react-query";
import type { ChatBucket, ChatHistoryMessage, ChatMessage } from "@/lib/types";
import { DEFAULT_CHAT_ID } from "./chat-shared";

export const HISTORY_PAGE_SIZE = 40;
export const RECENT_MESSAGE_LIMIT = HISTORY_PAGE_SIZE * 3;
type HistoryMode = "initial" | "earlier" | "refresh";
interface HistoryContext {
  activeId: () => string;
  bucket: (id: string) => ChatBucket | undefined;
  update: (id: string, patch: (bucket: ChatBucket) => Partial<ChatBucket>) => void;
  onLoaded: (id: string) => void;
}

function isTextReply(message: ChatMessage): boolean {
  return message.role === "assistant" && !message.kind && !message.extension &&
    (!message.media_type || message.media_type === "text") && !message.attachments?.length && !message.url && !message.delivery;
}

function mergeHistory(local: ChatMessage[], incoming: ChatHistoryMessage[], mode: HistoryMode): ChatMessage[] {
  const byId = new Map(local.filter((message) => message.id != null).map((message) => [message.id, message]));
  const byClient = new Map(local.filter((message) => message.cid).map((message) => [`${message.role}:${message.cid}`, message]));
  // 先为整页保留精确匹配，避免前面的同文旧回复占用后面带编号的实时消息。
  const exact = incoming.map((message) => (message.id != null ? byId.get(message.id) : undefined)
    ?? (message.cid ? byClient.get(`${message.role}:${message.cid}`) : undefined));
  const matched = new Set(exact.filter((message) => message !== undefined));
  const pending = mode === "earlier" ? [] : local.filter((message) => message.id == null && isTextReply(message));
  const messages: ChatMessage[] = incoming.map((message, index) => {
    let existing = exact[index];
    // 旧接口缺少 cid 时，只在到达时间相近的文本回复中一对一匹配。
    if (!existing && message.id != null && isTextReply(message) && message.ts != null) {
      const ts = message.ts;
      existing = pending.find((candidate) => !matched.has(candidate) && (!candidate.cid || !message.cid)
        && candidate.content === message.content && candidate.ts != null && Math.abs(candidate.ts - ts) <= 30);
    }
    if (!existing) return message;
    matched.add(existing);
    // 正文与附件是同一份展示内容。站内上传回填后整体替换乐观消息里的 Markdown 预览。
    const merged: ChatMessage = { ...existing, ...message, content: message.attachments?.length ? message.content : existing.content };
    if (!message.delivery && (existing.delivery === "submitting" || existing.delivery === "unknown")) merged.delivery = "submitted";
    return replaceEqualDeep(existing, merged);
  });
  messages.push(...local.filter((message) => !matched.has(message)));
  return messages.sort((a, b) => (a.ts ?? 0) - (b.ts ?? 0));
}

/** Release only persisted history; unsent/uncertain messages and live attachments stay available. */
export function compactHistory(bucket: ChatBucket, limit = RECENT_MESSAGE_LIMIT): Partial<ChatBucket> {
  const persisted = bucket.messages.filter((message) => message.id != null);
  if (persisted.length <= limit) return {};
  const recent = persisted.slice(-limit);
  const keep = new Set(recent);
  const messages = bucket.messages.filter((message) => message.id == null || message.awaitingReply || keep.has(message));
  // 单独保留的待处理消息可能远早于连续窗口，不能把翻页游标推进到它的位置。
  return { messages, earliestId: Math.min(...recent.flatMap(message => message.id ?? [])), hasMore: true };
}

/** Serializes history requests per conversation and preserves messages received during loading. */
export function createChatHistory(context: HistoryContext) {
  const requests = new Map<string, { refresh: boolean; promise: Promise<void>; controller: AbortController }>();
  async function load(chatId: string | undefined, mode: HistoryMode): Promise<void> {
    const id = chatId ?? context.activeId();
    const original = context.bucket(id);
    const inflight = requests.get(id);
    if (!original) return;
    if (inflight) {
      if (mode === "refresh") inflight.refresh = true;
      return inflight.promise;
    }
    if (mode === "initial" && original.historyLoaded) return;
    if (mode === "earlier" && (!original.hasMore || original.earliestId == null)) return;
    const ticket = { refresh: false, promise: Promise.resolve(), controller: new AbortController() };
    requests.set(id, ticket);
    context.update(id, () => mode === "earlier"
      ? { loadingEarlier: true, earlierError: null }
      : { historyLoading: true, historyError: null });
    ticket.promise = (async () => {
      try {
        let afterId = mode === "refresh" && original.historyLoaded
          ? original.latestId ?? Math.max(0, ...original.messages.map((message) => message.id ?? 0)) : undefined;
        while (true) {
          const { data } = await chatApi.history("web_user", HISTORY_PAGE_SIZE,
            id === DEFAULT_CHAT_ID ? undefined : id, mode === "earlier" ? original.earliestId : undefined, afterId, ticket.controller.signal);
          if (requests.get(id) !== ticket || !context.bucket(id)) return;
          const receivedId = Math.max(0, ...data.map((message) => message.id ?? 0));
          context.update(id, (bucket) => {
            const merged = mergeHistory(bucket.messages, data, mode);
            const messages = merged.length === bucket.messages.length && merged.every((message, index) => message === bucket.messages[index]) ? bucket.messages : merged;
            const ids = data.flatMap(message => message.id != null ? [message.id] : []);
            if (bucket.earliestId != null) ids.push(bucket.earliestId);
            return { messages, earliestId: ids.length ? Math.min(...ids) : undefined,
              latestId: Math.max(bucket.latestId ?? 0, receivedId), historyExpanded: mode === "earlier" || bucket.historyExpanded,
              historyLoaded: true,
              hasMore: mode === "refresh" && original.historyLoaded ? bucket.hasMore : data.length >= HISTORY_PAGE_SIZE };
          });
          if (afterId == null || data.length < HISTORY_PAGE_SIZE || receivedId <= afterId) break;
          afterId = receivedId;
        }
        if (mode !== "earlier" && !original.historyLoaded) context.onLoaded(id);
      } catch (error) {
        if (requests.get(id) === ticket && context.bucket(id)) context.update(id, () =>
          mode === "earlier" ? { earlierError: error } : { historyError: error });
      } finally {
        if (requests.get(id) === ticket) {
          requests.delete(id);
          if (context.bucket(id)) context.update(id, () => ({ historyLoading: false, loadingEarlier: false }));
          if (ticket.refresh) await load(id, "refresh");
        }
      }
    })();
    return ticket.promise;
  }
  return {
    load: (id?: string) => load(id, "initial"),
    earlier: (id?: string) => load(id, "earlier"),
    refresh: (id?: string) => load(id, "refresh"),
    cancel: (id?: string) => {
      const ids = id ? [id] : [...requests.keys()];
      for (const key of ids) {
        requests.get(key)?.controller.abort();
        requests.delete(key);
        if (context.bucket(key)) context.update(key, () => ({ historyLoading: false, loadingEarlier: false }));
      }
    },
  };
}
