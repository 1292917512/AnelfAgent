import type { ActivityRun, ChatMessage } from "./types";
import { DEFAULT_CHAT_ID } from "@/stores/chat-shared";

/** 会话状态仅从已有活动事实派生，消息送达不代表执行结束。 */
export function isChatRun(run: ActivityRun, chatId: string): boolean {
  return run.kind === "conversation" && run.source.channel === "webui"
    && (run.source.session || DEFAULT_CHAT_ID) === chatId;
}

export function hasActiveWork(run: ActivityRun): boolean {
  return run.status === "running" || run.entries.some((entry) => "status" in entry && ["running", "queued"].includes(entry.status));
}

export function activeChatRun(runs: readonly ActivityRun[], chatId: string): ActivityRun | undefined {
  for (let i = runs.length - 1; i >= 0; i--) {
    const run = runs[i];
    if (run?.status === "running" && isChatRun(run, chatId)) return run;
  }
  return undefined;
}

/** 消息身份先于历史同步到达。服务端水位还覆盖准备期间、工具轮中并入的输入。 */
export function submissionFinished(runs: readonly ActivityRun[], chatId: string, message: ChatMessage | undefined): boolean {
  if (!message) return false;
  return runs.some((run) => {
    if (!isChatRun(run, chatId) || run.status === "running" || run.ended_at == null) return false;
    if (run.message_id && message.cid === run.message_id) return true;
    if (message.id == null) return false;
    if (run.through_message_id != null) return message.id <= run.through_message_id;
    // 旧快照没有水位时，沿用服务端时间或明确的轮内合并通知。
    return (!run.message_id && message.ts != null && run.started_at >= message.ts)
      || run.entries.some((entry) => entry.kind === "notice" && entry.origin === "conversation"
        && entry.items.some((item) => item.message_id === String(message.id)));
  });
}
