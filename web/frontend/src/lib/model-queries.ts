import { queryOptions, useMutation, useQueryClient } from "@tanstack/react-query";
import type { GeneratedThinking } from "./types";
import { modelsApi } from "./api/models";

/** 模型选择与配置引导共用同一查询，模型配置变更统一使 priorities 失效。 */
export const modelPrioritiesQuery = () => queryOptions({
  queryKey: ["priorities"],
  queryFn: ({ signal }) => modelsApi.priorities(signal).then((response) => response.data),
  throwOnError: false,
});

export function useRefreshModels() {
  const cache = useQueryClient();
  return () => Promise.all(["priorities", "providerModels", "cogneeConfig", "configMeta"].map((key) => cache.invalidateQueries({ queryKey: [key] })));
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
