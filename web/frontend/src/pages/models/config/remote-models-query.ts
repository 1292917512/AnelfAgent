import { queryOptions } from "@tanstack/react-query";
import { providersApi } from "@/lib/api";
import type { ModelConfig, RemoteModelInfo } from "@/lib/types";

export function remoteModelsQuery(providerId: string) {
  return queryOptions({
    queryKey: ["remoteModels", providerId],
    queryFn: () => providersApi.remoteModels(providerId).then((response) => response.data),
    staleTime: 60_000,
    retry: false,
    throwOnError: false,
  });
}

/** 远端目录可能来自缓存。使用连接最新配置识别改名、删除和其他设备刚添加的模型。 */
export function importCandidates(
  rows: RemoteModelInfo[], configured: Pick<ModelConfig, "id" | "model">[], providerId: string, managed: boolean,
) {
  const remote = new Set(configured.map(item => item.model || item.id));
  const local = new Set(configured.map(item => item.id));
  return rows.map(row => {
    const short = row.id.split("/").pop() || row.id;
    const localId = row.suggested_id || (managed ? providerId + "/" + row.id : short);
    const added = remote.has(row.id) || local.has(localId);
    return { ...row, localId, added };
  });
}

/** 在受限并发度下逐项提交，以完成数报告进度，不能使用原数组下标。 */
export async function importBatch<T>(rows: T[], add: (item: T) => Promise<void>, progress: (done: number) => void) {
  let next = 0;
  let done = 0;
  await Promise.all(Array.from({ length: Math.min(3, rows.length) }, async () => {
    while (next < rows.length) {
      await add(rows[next++]!);
      progress(++done);
    }
  }));
}
