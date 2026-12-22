import { useReducer, type Dispatch } from "react";
import { useMutation } from "@tanstack/react-query";
import { memoryApi } from "@/lib/api";
import type { MemoryEdit, MemoryRecord } from "@/lib/types";

type EditAction =
  | { type: "open" | "rebase"; record: MemoryRecord }
  | { type: "change"; id: number; value: Partial<Pick<MemoryEdit, "content" | "importance">> }
  | { type: "close"; id: number }
  | { type: "saved"; submitted: MemoryEdit; version: number }
  | { type: "failed"; submitted: MemoryEdit; error: unknown };

export type EditDispatch = Dispatch<EditAction>;

function fromRecord(base: MemoryRecord): MemoryEdit {
  return { base, content: base.content, importance: base.importance };
}

/** 草稿跨页保留。回执只结算提交时的版本，核对后只把实际改动带到新版本。 */
function reduceDrafts(previous: ReadonlyMap<number, MemoryEdit>, action: EditAction) {
  const id = "record" in action ? action.record.id : "submitted" in action ? action.submitted.base.id : action.id;
  const current = previous.get(id);
  if (!current && action.type !== "open") return previous;
  if ("submitted" in action && current?.base !== action.submitted.base) return previous;
  const next = new Map(previous);
  if (action.type === "open") {
    next.set(id, fromRecord(action.record));
  } else if (current) {
    switch (action.type) {
      case "close":
        next.delete(id);
        break;
      case "change":
        next.set(id, { ...current, ...action.value });
        break;
      case "failed":
        next.set(id, { ...current, error: action.error });
        break;
      case "saved": {
        const { content, importance } = action.submitted;
        if (content === current.content && importance === current.importance) next.delete(id);
        else next.set(id, {
          ...current, error: undefined, base: { ...current.base, content, importance, version: action.version },
        });
        break;
      }
      case "rebase":
        next.set(id, {
          base: action.record,
          content: current.content === current.base.content ? action.record.content : current.content,
          importance: current.importance === current.base.importance ? action.record.importance : current.importance,
        });
    }
  }
  return next;
}

export function useMemoryEdits(refresh: () => void) {
  const [drafts, dispatch] = useReducer(reduceDrafts, new Map<number, MemoryEdit>());
  const read = useMutation({
    mutationFn: (id: number) => memoryApi.ltm.get(id).then(r => r.data),
    onSuccess: record => dispatch({ type: "open", record }),
  });
  const save = useMutation({
    mutationFn: ({ base, content, importance }: MemoryEdit) =>
      memoryApi.ltm.update(base.id, content, importance, base.version).then(r => r.data),
    onSuccess: ({ version }, submitted) => {
      dispatch({ type: "saved", submitted, version });
      refresh();
    },
    onError: (error, submitted) => dispatch({ type: "failed", submitted, error }),
  });
  return {
    drafts, dispatch, open: read.mutate, save: save.mutate, readError: read.error,
    pending: read.isPending || save.isPending,
  };
}
