import { queryOptions, type QueryClient, type UseQueryResult } from "@tanstack/react-query";
import { statusApi } from "./api/status";
import type { AgentStatusResponse, ThinkingSnapshot } from "./types";

/** 复用总览和顶栏的查询身份；运行态只作观测，不驱动智能体调度。 */
export const runtimeStatusQuery = () => queryOptions({
  queryKey: ["status"],
  queryFn: ({ signal }) => statusApi.get(signal).then((response) => response.data),
  retry: false, throwOnError: false,
  staleTime: 2000,
});

export const runtimeThinkingQuery = () => queryOptions({
  queryKey: ["thinking"],
  queryFn: ({ signal }) => statusApi.thinking(signal).then(({ data }) => Object.keys(data).length ? data : null),
  retry: false, throwOnError: false,
  staleTime: 2000,
});

export const runtimeComponentsQuery = () => queryOptions({
  queryKey: ["components"],
  queryFn: ({ signal }) => statusApi.components(signal).then(({ data }) => data),
  staleTime: 10_000, throwOnError: false,
});

export function runtimeIsIdle(status: AgentStatusResponse["status"]) {
  return status?.mind_phase === "idle" && !status.queue_size && !status.pending_sessions;
}

type Snapshot<T> = Pick<UseQueryResult<T>, "isSuccess" | "data" | "dataUpdatedAt">;

/** 优先比较服务端采集时间。摘要已变化时不能用先前的会话拼出新队列。 */
export function runtimeInbox(statusQuery: Snapshot<AgentStatusResponse>, thinkingQuery: Snapshot<ThinkingSnapshot | null>) {
  const status = statusQuery.isSuccess ? statusQuery.data?.status : undefined;
  const thinking = thinkingQuery.isSuccess ? thinkingQuery.data ?? null : null;
  const messages = thinking?.pending_messages;
  const newer = thinking?.inbox_at != null && status?.inbox_at != null
    ? thinking.inbox_at >= status.inbox_at
    : thinkingQuery.dataUpdatedAt > statusQuery.dataUpdatedAt;
  const latest = messages && (!status || newer);
  const count = latest ? messages.length : status?.pending_sessions ?? messages?.length;
  const changed = !latest && status?.inbox_revision != null && thinking?.inbox_revision != null
    && status.inbox_revision !== thinking.inbox_revision;
  const stale = messages && (messages.length !== count || changed);
  const idle = !latest && runtimeIsIdle(status);
  const snapshot = thinking && (stale || idle)
    ? { ...thinking, pending_messages: stale ? [] : messages, attention: idle ? [] : thinking.attention }
    : thinking;
  const details = snapshot?.pending_messages ?? [];
  const timed = details.length > 0 && details.every((m) => m.kind && m.waiting_seconds != null);
  let wait = count ? status?.oldest_direct_wait_seconds ?? 0 : 0;
  let unseen = wait;
  let unhandled = 0;
  if (timed) {
    const selected = new Set(snapshot?.attention?.flatMap((frame) => frame.selected));
    if (latest) wait = 0;
    unseen = 0;
    for (const item of details) {
      if (item.kind === "activity") continue;
      if (latest) wait = Math.max(wait, item.waiting_seconds ?? 0);
      if (item.state === "pending") unseen = Math.max(unseen, item.unseen_seconds ?? item.waiting_seconds ?? 0);
      if (!selected.has(item.scope) && item.state !== "deferred" && item.state !== "presenting") {
        unhandled = Math.max(unhandled, item.unhandled_seconds ?? 0);
      }
    }
  }
  if (count && !latest) unseen = status?.oldest_unseen_seconds ?? unseen;
  // 展示与接手分别计时。新补充不会抹掉已展示来信的等待，明确延后或正在处理时不报积压。
  const attentionWait = Math.max(unseen >= 15 ? unseen : 0, unhandled >= 60 ? unhandled : 0);
  return { count, wait, delayed: unseen >= 15, unseen, attentionWait, snapshot };
}

/** 终态信号只触发核对，队列里可能已经有新工作，不能直接把运行态写成空闲。 */
export function refreshBusyRuntime(client: QueryClient) {
  const statusKey = runtimeStatusQuery().queryKey;
  const thinkingKey = runtimeThinkingQuery().queryKey;
  const status = client.getQueryData(statusKey)?.status;
  const thinking = client.getQueryData(thinkingKey);
  if ((status && !runtimeIsIdle(status)) || client.isFetching({ queryKey: statusKey })) {
    void client.invalidateQueries({ queryKey: statusKey });
  }
  if (thinking?.attention?.length || thinking?.pending_messages?.length || thinking?.general_tasks?.length || client.isFetching({ queryKey: thinkingKey })) {
    void client.invalidateQueries({ queryKey: thinkingKey });
  }
}
