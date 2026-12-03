import type { ReactNode } from "react";
import { ArrowUpRight } from "lucide-react";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { memoryRecordId, noteHref } from "@/lib/memory-navigation";

/** 保留正在查阅的诊断、图谱或对话，在独立页面读取当前原件。 */
function SourceLink({ to, label, children }: { to?: string; label: string; children: ReactNode }) {
  if (!to) return <>{children}</>;
  return <Link to={to} target="_blank" rel="noreferrer" aria-label={label} title={label}
    className="text-accent underline-offset-2 hover:underline break-words">
    {children}<ArrowUpRight size={12} aria-hidden="true" className="ml-0.5 inline" />
  </Link>;
}

export function MemoryRecordLink({ reference }: { reference: string | number }) {
  const { t } = useTranslation("memory");
  const id = memoryRecordId(reference);
  return <SourceLink to={id ? `/memory?tab=ltm&memory=${id}` : undefined} label={t("recall.openRecord", { id })}>
    {id ? `mem:${id}` : String(reference)}
  </SourceLink>;
}

export function NoteSourceLink({ path, line, children }: { path: string; line?: number; children: ReactNode }) {
  const { t } = useTranslation("memory");
  const to = noteHref(path, line);
  return <SourceLink to={to} label={t("recall.openNote", { path: line ? `${path}:${line}` : path })}>
    {children}
  </SourceLink>;
}

export function CitingNoteLink({ location }: { location: string }) {
  const { t } = useTranslation("memory");
  const match = /^(.*):([1-9]\d*)$/.exec(location);
  return <NoteSourceLink path={match?.[1] ?? location} line={match ? Number(match[2]) : undefined}>
    {t("recall.viaNote", { path: location })}
  </NoteSourceLink>;
}
