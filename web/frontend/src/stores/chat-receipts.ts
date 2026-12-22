import { chatApi } from "@/lib/api";
import { submissionFinished } from "@/lib/chat-activity";
import type { ActivityRun, ChatBucket, ChatMessage, FinalReceipt, MessageReceipt } from "@/lib/types";

type Status = MessageReceipt["status"];

export function isFinalReceipt(status?: string): status is FinalReceipt {
  return status === "cancelled" || status === "failed" || status === "completed"
    || status === "interrupted" || status === "delivered";
}

/** 输入结算只释放对应消息的等待状态。运行中的工作仍由活动记录独立驱动。 */
export function reconcileSubmissions(
  bucket: ChatBucket, runs: readonly ActivityRun[], chatId: string, finishedCid?: string, status?: FinalReceipt,
): Partial<ChatBucket> | undefined {
  if (!bucket.sending && !status) return;
  const current = bucket.sendingCid ? bucket.messages.find(item => item.cid === bucket.sendingCid)
    : [...bucket.messages].reverse().find(item => item.role === "user");
  let messages = bucket.messages;
  let remaining: ChatMessage | undefined;
  let finishedCurrent = !!finishedCid && finishedCid === bucket.sendingCid;
  for (const [index, message] of bucket.messages.entries()) {
    if (message.role !== "user") continue;
    const matched = !!finishedCid && message.cid === finishedCid;
    const waiting = bucket.sending && (message === current || message.awaitingReply);
    const confirmed = matched && status && !isFinalReceipt(message.delivery) ? status : message.delivery;
    const done = waiting && (matched || isFinalReceipt(confirmed) || submissionFinished(runs, chatId, message));
    if (done && message === current) finishedCurrent = true;
    if (waiting && !done) remaining = message;
    if (confirmed === message.delivery && !(done && message.awaitingReply)) continue;
    if (messages === bucket.messages) messages = messages.slice();
    messages[index] = { ...message, delivery: confirmed, awaitingReply: false };
  }
  if (!finishedCurrent) return messages === bucket.messages ? undefined : { messages };
  return {
    messages, sending: !!remaining, sendingCid: remaining?.cid,
    sendingSince: remaining ? bucket.sendingSince : null,
  };
}

/** 同一会话同一编号只查一次。请求失败没有终态含义。 */
export function createReceiptChecks(receive: (chatId: string, cid: string, status: FinalReceipt) => void) {
  const pending = new Map<string, Promise<Status>>();
  return function checkReceipt(chatId: string, cid: string): Promise<Status> {
    const key = JSON.stringify([chatId, cid]);
    const current = pending.get(key);
    if (current) return current;
    const request = chatApi.receipt(chatId, cid).then(({ data }) => {
      if (isFinalReceipt(data.status)) receive(chatId, cid, data.status);
      return data.status ?? "unknown";
    }, (): Status => "unknown").finally(() => pending.delete(key));
    pending.set(key, request);
    return request;
  };
}
