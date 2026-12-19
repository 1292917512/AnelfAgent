import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { History } from "lucide-react";
import { Button, Modal } from "@/components/ui";
import { QueryError } from "@/components/common/AsyncState";
import { MemoryNavigationPanel } from "@/components/common/MemoryNavigationPanel";
import { chatApi } from "@/lib/api";

export function WorkHistory({ chatId }: { chatId: string }) {
  const [open, setOpen] = useState(false);
  const { t } = useTranslation("chat");
  return <>
    <Button variant="ghost" size="icon" title={t("workHistory")} aria-label={t("workHistory")} onClick={() => setOpen(true)}>
      <History size={15} />
    </Button>
    {open && <Modal open onClose={() => setOpen(false)} title={t("workHistory")}>
      <Receipts chatId={chatId} />
    </Modal>}
  </>;
}

function Receipts({ chatId }: { chatId: string }) {
  const { t } = useTranslation("chat");
  const query = useQuery({
    queryKey: ["chat-work-history", chatId],
    queryFn: ({ signal }) => chatApi.workHistory(chatId, signal).then(response => response.data),
    gcTime: 0, retry: false,
  });
  if (query.isError) return <QueryError compact error={query.error} retry={() => void query.refetch()} />;
  if (query.isPending) return <p role="status">{t("common:loading")}</p>;
  if (!query.data.length) return <p className="text-sm text-muted">{t("workHistoryEmpty")}</p>;
  return <div className="space-y-2">{query.data.map(record => (
    <details key={record.row_id} className="rounded-md bg-secondary px-3 py-2 text-sm">
      <summary className="cursor-pointer">{new Date(record.timestamp * 1000).toLocaleString()} · {t(`workCoverage.${record.coverage}`)}</summary>
      {record.request && <p className="mt-2 whitespace-pre-wrap break-words text-xs">{t("requestEvidence")} · {record.request}</p>}
      <pre className="mt-2 whitespace-pre-wrap break-words text-xs">{record.summary}</pre>
      {record.follow_up && <p className="mt-2 whitespace-pre-wrap break-words text-xs">{t("followUpEvidence")} · {record.follow_up}</p>}
      {record.reference && <MemoryNavigationPanel reference={record.reference} chatId={chatId} />}
    </details>
  ))}</div>;
}
