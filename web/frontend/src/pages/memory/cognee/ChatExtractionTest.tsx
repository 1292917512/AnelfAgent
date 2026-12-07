import { useMutation } from "@tanstack/react-query";
import { FlaskConical } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui";
import { sameValue } from "@/hooks/useDraft";
import { memoryApi } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api/client";
import type { CogneeChatModelConfig } from "@/lib/types";

export function ChatExtractionTest({ draft, disabled }: { draft: CogneeChatModelConfig; disabled: boolean }) {
  const { t } = useTranslation("memory");
  const probe = useMutation({
    mutationFn: (chat: CogneeChatModelConfig) => memoryApi.cognee.testChat(chat).then(r => r.data),
    retry: false,
    gcTime: 0,
  });
  const current = sameValue(probe.variables, draft);
  const result = current ? probe.data : undefined;
  const incomplete = (draft.source === "model" && !draft.model_id)
    || (draft.source === "custom" && !draft.model.trim());
  return <>
    <Button type="button" disabled={disabled || incomplete} loading={probe.isPending} onClick={() => probe.mutate(draft)}>
      {!probe.isPending && <FlaskConical size={14} />}
      {t(probe.isPending ? "cognee.testingChat" : "cognee.testChat")}
    </Button>
    <p className="w-full text-xs leading-relaxed text-muted">{t("cognee.testChatHint")}</p>
    {result && <p role="status" className="w-full break-words text-sm text-ok">
      {t("cognee.testChatSuccess", {
        model: result.model,
        mode: result.instructor_mode
          ? t(`cognee.outputModes.${result.instructor_mode}`, { defaultValue: result.instructor_mode })
          : t("cognee.instructorModeAutoShort"),
        nodes: result.node_count, edges: result.edge_count, seconds: (result.elapsed_ms / 1000).toFixed(1),
      })}
    </p>}
    {current && probe.isError && <p role="alert" className="w-full break-words text-sm text-danger">
      {apiErrorMessage(probe.error, t("cognee.testChatFailed"))}
    </p>}
  </>;
}
