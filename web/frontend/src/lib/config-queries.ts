import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { configMetaApi } from "./api/config";
import type { ConfigFieldState } from "./types";

export const configMetaQuery = queryOptions({
  queryKey: ["configMeta"],
  queryFn: ({ signal }) => configMetaApi.list(signal).then(({ data }) => data),
  throwOnError: false,
});

/** 用服务端生效值更新已有字段，目录变动或回执缺项时重新读取。 */
export async function applyConfigUpdates(client: QueryClient, keys: string[], updates: ConfigFieldState[]) {
  if (!keys.length) return;
  const { queryKey } = configMetaQuery;
  const filter = { queryKey, exact: true };
  const refreshing = client.isFetching(filter) > 0;
  if (refreshing) await client.cancelQueries(filter);
  const cached = client.getQueryData(queryKey);
  if (!cached) {
    if (refreshing) await client.invalidateQueries(filter);
    return;
  }

  const pending = new Map(updates?.map((field) => [field.key, field]));
  if (!keys.every((key) => pending.has(key))) return client.invalidateQueries(filter);
  const groups = cached.groups.map((group) => {
    if (!pending.size || !group.items.some((item) => pending.has(item.key))) return group;
    const items = group.items.map((item) => {
      const state = pending.get(item.key);
      if (!state) return item;
      pending.delete(item.key);
      return { ...item, ...state };
    });
    return { ...group, items };
  });
  client.setQueryData(queryKey, { groups });
  if (refreshing || pending.size) await client.invalidateQueries(filter);
}

export async function saveConfigField(client: QueryClient, key: string, value: unknown) {
  const { data } = await configMetaApi.save(key, value);
  await applyConfigUpdates(client, [key], data.updates);
}
