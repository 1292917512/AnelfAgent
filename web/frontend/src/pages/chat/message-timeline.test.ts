import { expect, it } from "vitest";
import type { ChatMessage, ConversationFold } from "@/lib/types";
import { indexFolds, messageTimeline } from "./message-timeline";

function fold(id: number, start: number, end: number): ConversationFold {
  return { id, from_msg_id: start, to_msg_id: end, summary: "", folded_count: end - start, created_ns: 1 };
}

it("groups interleaved arrivals once and keeps nested branches behind their outer marker", () => {
  const messages = [1, 2, 5, 3, 4].map((id, ts) => ({ id, role: "user", ts, content: String(id) }));
  const inner = fold(1, 2, 3), outer = fold(2, 1, 4);
  for (const folds of [[inner, outer], [outer, inner]]) {
    const rows = messageTimeline(messages, indexFolds(folds));
    expect(rows.map(row => row.key)).toEqual(["msg-1-user", "msg-5-user", "fold-2"]);
    expect(rows[2]?.data).toMatchObject({ fold: outer, messages: [{ id: 2 }, { id: 3 }, { id: 4 }] });
  }
  expect(messageTimeline(messages, indexFolds([inner])).map(row => row.key))
    .toEqual(["msg-1-user", "msg-2-user", "msg-5-user", "fold-1", "msg-4-user"]);
});

it("preserves local drafts, media and stable timestamp ties between disjoint folds", () => {
  const messages: ChatMessage[] = [
    { id: 2, role: "user", content: "first", ts: 10 },
    { role: "user", cid: "unsent", content: "draft" },
    { id: 3, role: "user", content: "", media_type: "image", ts: 10 },
    { id: 4, role: "user", content: "next", ts: 10 },
    { id: 5, role: "assistant", kind: "tool_summary", content: "summary" },
    { id: 6, role: "user", content: "", attachments: [{ media_type: "image", url: "/api/chat/files/image/a.png", caption: "" }] },
    { id: 7, role: "user", content: "", attachments: [] },
  ];
  const rows = messageTimeline(messages, indexFolds([fold(1, 1, 2), fold(2, 3, 4)]));
  expect(rows.map(row => row.key)).toEqual(["fold-1", "msg-unsent-user", "msg-3-user", "fold-2", "msg-6-user"]);
});
