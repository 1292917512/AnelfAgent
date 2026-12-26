import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { modelsApi } from "@/lib/api";
import { isApiConflict } from "@/lib/api/client";
import type { RoutingSettings } from "@/lib/types";

const routingKey = ["modelRouting"] as const;

export function useRouting() {
  return useQuery({
    queryKey: routingKey,
    queryFn: ({ signal }) => modelsApi.routing(signal).then(r => r.data),
    throwOnError: false,
  });
}

export function useSaveRouting() {
  const cache = useQueryClient();
  const refresh = useCallback(() => cache.invalidateQueries({ queryKey: routingKey }), [cache]);
  return useMutation({
    mutationFn: (change: Pick<RoutingSettings, "policy" | "revision">) => modelsApi.saveRouting(change),
    retry: false,
    onSuccess: async ({ data }) => {
      await cache.cancelQueries({ queryKey: routingKey });
      cache.setQueryData(routingKey, data);
      await cache.invalidateQueries({ queryKey: ["priorities"] });
    },
    onError: (error) => { if (isApiConflict(error)) void refresh(); },
  });
}
