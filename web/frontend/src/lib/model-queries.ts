import { queryOptions, useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import type { GeneratedThinking } from "./types";
import { modelsApi } from "./api/models";

/** 模型选择与配置引导共用同一查询，模型配置变更统一使 priorities 失效。 */
export const modelPrioritiesQuery = () => queryOptions({
  queryKey: ["priorities"],
  queryFn: ({ signal }) => modelsApi.priorities(signal).then((response) => response.data),
  refetchInterval: query => query.state.data && Object.values(query.state.data).some(
    rows => rows.some(row => row.account && row.enabled),
  ) ? 30000 : false,
  throwOnError: false,
});

const modelQueries = ["priorities", "providerModels", "subAgents", "cogneeConfig", "configMeta", "modelRouting"];

/** 跨设备和工具变更只刷新本机可读的配置，避免自动拉取供应商远程目录。 */
export function refreshModelState(cache: QueryClient) {
  void cache.invalidateQueries({ queryKey: ["remoteModels"], refetchType: "none" });
  return Promise.all([...modelQueries, "providers", "providerAccount"]
    .map(key => cache.invalidateQueries({ queryKey: [key] })));
}

export function useRefreshModels() {
  const cache = useQueryClient();
  return useCallback(() => Promise.all(modelQueries
    .map((key) => cache.invalidateQueries({ queryKey: [key] }))), [cache]);
}

export function useGenerateThinking(modelId: string, onGenerated?: (result: GeneratedThinking) => void) {
  const refresh = useRefreshModels();
  return useMutation({
    mutationKey: ["generateThinking", modelId],
    mutationFn: (regenerate: boolean) => modelsApi.generateThinking(modelId, regenerate ? { regenerate } : {}),
    retry: false,
    onSuccess: async (result) => {
      onGenerated?.(result);
      await refresh();
    },
  });
}
