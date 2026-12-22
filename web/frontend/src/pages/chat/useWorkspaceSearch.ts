import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { workspaceApi } from "@/lib/api";
import type { WorkspaceRoot } from "@/lib/types";

/** 输入变化即撤下旧结果并取消多余请求。只有新词稳定后才读取候选。 */
export function useWorkspaceSearch(input: string, root: WorkspaceRoot, delay: number) {
  const term = input.trim();
  const [settled, setSettled] = useState("");
  useEffect(() => {
    if (!term || term === settled) return;
    const timer = setTimeout(() => setSettled(term), delay);
    return () => clearTimeout(timer);
  }, [term, settled, delay]);

  const query = term === settled ? term : "";
  const search = useQuery({
    queryKey: ["workspace-search", root, query],
    queryFn: ({ signal }) => workspaceApi.search(query, 30, root, signal).then(response => response.data.files),
    enabled: !!query, gcTime: 0, retry: false, throwOnError: false,
  });
  const waiting = !!term && (!query || search.isFetching);
  return {
    waiting,
    hits: query && !waiting && !search.error ? search.data : undefined,
    error: query && !waiting ? search.error : null,
    retry: () => { if (query) void search.refetch(); },
  };
}
