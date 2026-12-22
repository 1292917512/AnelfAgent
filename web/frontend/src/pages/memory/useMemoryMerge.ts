import { useCallback, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { memoryApi } from "@/lib/api";
import type { MergeCandidate } from "@/lib/types";

interface MergeDraft {
  selection: MergeCandidate[];
  content: string;
}

function changedSources(error: unknown, draft?: MergeDraft) {
  if (!isAxiosError<{ detail?: { changed_ids?: number[] } }>(error) || error.response?.status !== 409) return;
  const ids = new Set(error.response.data?.detail?.changed_ids);
  return draft?.selection.filter(item => !ids.size || ids.has(item.id));
}

export function useMemoryMerge(refresh: () => void) {
  const { t } = useTranslation("memory");
  const [selected, setSelected] = useState(() => new Map<number, MergeCandidate>());
  const [open, setOpen] = useState(false);
  const [content, setContent] = useState("");
  const toggle = useCallback((item: MergeCandidate) => {
    setSelected(previous => {
      const next = new Map(previous);
      if (!next.delete(item.id)) next.set(item.id, item);
      return next;
    });
  }, []);
  const remove = useCallback((id: number) => {
    setSelected(previous => {
      if (!previous.has(id)) return previous;
      const next = new Map(previous);
      next.delete(id);
      return next;
    });
  }, []);
  const accept = (item: MergeCandidate) => setSelected(previous => new Map(previous).set(item.id, item));

  const mutation = useMutation({
    mutationFn: async (draft: MergeDraft) => {
      const { data } = await memoryApi.ltm.merge(draft.selection, draft.content);
      const committed = new Set([data?.keep_id, ...(data?.merged_from ?? [])]);
      if (!data?.ok || committed.size !== draft.selection.length || draft.selection.some(item => !committed.has(item.id))) {
        throw new Error(t("mergeIncomplete"));
      }
    },
    onSuccess: () => {
      setSelected(new Map());
      setContent("");
      setOpen(false);
      refresh();
    },
    onError: error => {
      if (isAxiosError(error) && error.response?.status === 409) refresh();
    },
  });
  const conflicts = changedSources(mutation.error, mutation.variables);
  const changed = new Set(conflicts?.filter(item => selected.get(item.id)?.version === item.version).map(item => item.id));
  const submit = () => mutation.mutate({ selection: Array.from(selected.values()), content: content.trim() });
  return {
    open, setOpen, selected, toggle, remove, accept, content, setContent, submit, changed,
    pending: mutation.isPending, error: conflicts ? null : mutation.error,
  };
}
