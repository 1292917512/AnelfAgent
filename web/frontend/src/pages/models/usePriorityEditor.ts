import { useMutation } from "@tanstack/react-query";
import { arrayMove } from "@dnd-kit/sortable";
import type { DragEndEvent } from "@dnd-kit/core";
import { modelsApi } from "@/lib/api";
import { useRefreshModels } from "@/lib/model-queries";
import { useModelPin, usePriorities } from "@/components/models/ModelSelect";
import type { ModelPriorityItem } from "@/lib/types";

type Change = { modelType: string; items: ModelPriorityItem[] } | { id: string; enabled: boolean };

/** 只在当前面板预览待保存的值，失败后直接显示最近一次成功的服务端快照。 */
export function usePriorityEditor(activeType: string) {
  const query = usePriorities();
  const refresh = useRefreshModels();
  const pin = useModelPin();
  const update = useMutation({
    mutationFn: async (change: Change) => {
      if ("items" in change) await modelsApi.setPriority(change.modelType, change.items.map(item => item.id));
      else await modelsApi.update(change.id, { enabled: change.enabled },
        query.data?.[activeType]?.find(item => item.id === change.id)?.config_revision);
    },
    retry: false,
    onSettled: refresh,
  });

  const busy = update.isPending || pin.isPending;
  const priorities = query.data ?? {};
  const saved = priorities[activeType] ?? [];
  const pending = update.isPending ? update.variables : undefined;
  const currentItems = pending && "items" in pending
    ? pending.modelType === activeType ? pending.items : saved
    : pending ? saved.map(item => item.id === pending.id
      ? { ...item, enabled: pending.enabled, model_enabled: pending.enabled } : item) : saved;

  function handleDragEnd({ active, over }: DragEndEvent) {
    if (busy || !over || active.id === over.id) return;
    const from = saved.findIndex(item => item.id === active.id);
    const to = saved.findIndex(item => item.id === over.id);
    if (from < 0 || to < 0) return;
    pin.reset();
    update.mutate({ modelType: activeType, items: arrayMove(saved, from, to) });
  }

  return {
    priorities, currentItems, busy, handleDragEnd,
    error: update.error ?? pin.error ?? query.error,
    retry: () => { update.reset(); pin.reset(); void query.refetch(); },
    toggleEnabled: (id: string, enabled: boolean) => {
      if (!busy) { pin.reset(); update.mutate({ id, enabled }); }
    },
    onPin: (modelId: string) => {
      if (!busy) { update.reset(); pin.mutate({ modelId, modelType: activeType }); }
    },
  };
}
