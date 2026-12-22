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

/** 状态摘要和会话预览分别轮询。新摘要已清空的队列不能再沿用旧预览。 */
export function runtimeInbox(statusQuery: Snapshot<AgentStatusResponse>, thinkingQuery: Snapshot<ThinkingSnapshot | null>) {
  const status = statusQuery.isSuccess ? statusQuery.data?.status : undefined;
  const thinking = thinkingQuery.isSuccess ? thinkingQuery.data ?? null : null;
  const messages = thinking?.pending_messages;
  const latest = messages && thinkingQuery.dataUpdatedAt > statusQuery.dataUpdatedAt;
  const count = latest ? messages.length : status?.pending_sessions ?? messages?.length;
  const wait = count ? status?.oldest_direct_wait_seconds ?? 0 : 0;
  const snapshot = messages && count === 0 && messages.length ? { ...thinking, pending_messages: [] } : thinking;
  return { count, wait, delayed: wait >= 15, snapshot };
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
  if (thinking?.pending_messages?.length || thinking?.general_tasks?.length || client.isFetching({ queryKey: thinkingKey })) {
    void client.invalidateQueries({ queryKey: thinkingKey });
  }
}
