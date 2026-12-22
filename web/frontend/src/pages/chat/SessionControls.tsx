import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Brain, ReceiptText } from "lucide-react";
import { useTranslation } from "react-i18next";
import { chatApi } from "@/lib/api";
import type { MemoryMode, MessageReceipt } from "@/lib/types";
import { useChatStore } from "@/stores/chat-store";

const modes: MemoryMode[] = ["normal", "read-only", "off"];

export function MemoryAccess({ chatId }: { chatId: string }) {
  const { t } = useTranslation("chat");
  const client = useQueryClient();
  const key = ["chat-memory-mode", chatId];
  const current = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => (await chatApi.memoryMode(chatId, signal)).data,
    retry: false,
    throwOnError: false,
  });
  const change = useMutation({
    mutationFn: async (mode: MemoryMode) => (await chatApi.setMemoryMode(chatId, mode)).data,
    onMutate: () => client.cancelQueries({ queryKey: key }),
    onSuccess: mode => client.setQueryData(key, mode),
    onError: () => client.invalidateQueries({ queryKey: key }),
  });
  if (current.isError) return <button type="button" className="text-xs text-warn" disabled={current.isFetching}
    onClick={() => void current.refetch()}>
    {t("memoryAccess.label")} · {t("common:retry")}
  </button>;
  return <label title={t("memoryAccess.hint")} className="flex min-w-0 items-center gap-1 text-xs text-muted">
    <Brain size={14} aria-hidden />
    <select className="max-w-28 cursor-pointer truncate rounded border border-border bg-elevated p-1"
      aria-label={t("memoryAccess.label")} disabled={!current.data || change.isPending}
      value={current.data ?? ""} onChange={e => {
        const mode = modes.find(value => value === e.target.value);
        if (mode) change.mutate(mode);
      }}>
      {!current.data && <option value="">…</option>}
      {modes.map(mode => <option key={mode} value={mode}>{t(`memoryAccess.${mode}`)}</option>)}
    </select>
  </label>;
}

export function ReceiptStatus({ cid, resolved }: { cid: string; resolved?: boolean }) {
  const { t } = useTranslation("chat");
  const [result, setResult] = useState<MessageReceipt["status"]>();
  const [busy, setBusy] = useState(false);
  async function check() {
    setBusy(true);
    try {
      const { activeChatId, checkReceipt } = useChatStore.getState();
      setResult(await checkReceipt(activeChatId, cid));
    } finally {
      setBusy(false);
    }
  }
  return <button type="button" title={t("receipt.label")} aria-label={t("receipt.label")}
    disabled={busy} onClick={() => void check()} className="flex items-center gap-1 text-muted hover:text-accent">
    <ReceiptText size={12} />
    <span aria-live="polite">{busy ? "…" : !resolved && result && t(`receipt.${result}`)}</span>
  </button>;
}
