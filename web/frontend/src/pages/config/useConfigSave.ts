import { useMutation, useQueryClient } from "@tanstack/react-query";
import { saveConfigField } from "@/lib/config-queries";
import { useCopyFeedback } from "@/hooks/useCopyFeedback";

export function useConfigSave(key: string, relatedKey?: string) {
  const queryClient = useQueryClient();
  const [saved, triggerSaved] = useCopyFeedback(1500);
  const mutation = useMutation({
    scope: { id: `config:${relatedKey || key}` },
    mutationFn: (value: unknown) => saveConfigField(queryClient, key, value),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["entity-detail"] });
      triggerSaved();
    },
  });
  const save = (value: unknown, onCommitted?: () => void) => mutation.mutate(value, { onSuccess: onCommitted });
  return { save, saving: mutation.isPending, saved, error: mutation.error };
}
