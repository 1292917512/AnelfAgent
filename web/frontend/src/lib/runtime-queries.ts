import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { statusApi } from "./api/status";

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

/** 终态信号只触发核对，队列里可能已经有新工作，不能直接把运行态写成空闲。 */
export function refreshBusyRuntime(client: QueryClient) {
  const statusKey = runtimeStatusQuery().queryKey;
  const thinkingKey = runtimeThinkingQuery().queryKey;
  const status = client.getQueryData(statusKey)?.status;
  const thinking = client.getQueryData(thinkingKey);
  if ((status && (status.mind_phase !== "idle" || status.queue_size)) || client.isFetching({ queryKey: statusKey })) {
    void client.invalidateQueries({ queryKey: statusKey });
  }
  if (thinking?.pending_messages?.length || thinking?.general_tasks?.length || client.isFetching({ queryKey: thinkingKey })) {
    void client.invalidateQueries({ queryKey: thinkingKey });
  }
}
