import type { ChatMessage, ConversationFold } from "@/lib/types";

export function messageKey(message: ChatMessage) {
  return `msg-${message.id ?? message.cid ?? message.localKey ?? message.ts ?? 0}-${message.role}`;
}

interface FoldEntry {
  kind: "fold";
  ts: number;
  key: string;
  data: { fold: ConversationFold; messages: ChatMessage[] };
}

type TimelineEntry = FoldEntry | { kind: "message"; ts: number; key: string; data: ChatMessage };

/** 与存储层一致，嵌套时以最外层换向为准。按起点排序后只需保留终点递增的区间。 */
export function indexFolds(folds: readonly ConversationFold[] = []) {
  const ranges: ConversationFold[] = [];
  for (const fold of [...folds].sort((a, b) => a.from_msg_id - b.from_msg_id || a.id - b.id)) {
    if (!ranges.length || ranges[ranges.length - 1]!.to_msg_id < fold.to_msg_id) ranges.push(fold);
  }
  return {
    pivots: new Set(folds.map(fold => fold.from_msg_id)),
    covering(id: number) {
      let start = 0, end = ranges.length;
      while (start < end) {
        const mid = Math.floor((start + end) / 2);
        if (ranges[mid]!.to_msg_id < id) start = mid + 1;
        else end = mid;
      }
      const fold = ranges[start];
      return fold && fold.from_msg_id < id ? fold : undefined;
    },
  };
}

/** 消息展示按时间排序，归属按行号判断。迟到消息穿插在同一段时仍只渲染一个折叠入口。 */
export function messageTimeline(messages: readonly ChatMessage[] = [], index: ReturnType<typeof indexFolds>): TimelineEntry[] {
  const entries: TimelineEntry[] = [];
  const groups = new Map<number, FoldEntry>();
  let ts = 0;
  for (const message of messages) {
    if (message.kind === "tool_summary" || (!message.content && !message.media_type && !message.attachments?.length && !message.extension)) continue;
    ts = message.ts ?? ts;
    const fold = message.id != null && index.pivots.size ? index.covering(message.id) : undefined;
    if (!fold) {
      entries.push({ kind: "message", ts, key: messageKey(message), data: message });
      continue;
    }
    let entry = groups.get(fold.id);
    if (!entry) {
      entry = { kind: "fold", ts, key: "fold-" + fold.id, data: { fold, messages: [] } };
      groups.set(fold.id, entry);
      entries.push(entry);
    }
    entry.data.messages.push(message);
    if (message.id === fold.to_msg_id) entry.ts = ts;
  }
  return entries.sort((a, b) => a.ts - b.ts);
}
