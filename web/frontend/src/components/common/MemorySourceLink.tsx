import type { ReactNode } from "react";
import { ArrowUpRight } from "lucide-react";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { memoryRecordId, memoryReferenceHref, memoryTagHref, noteHref } from "@/lib/memory-navigation";

/** 保留正在查阅的诊断、图谱或对话，在独立页面读取当前原件。 */
export function MemorySourceLink({ to, label, children }: { to?: string; label?: string; children: ReactNode }) {
  if (!to) return <>{children}</>;
  return <Link to={to} target="_blank" rel="noreferrer" aria-label={label} title={label}
    className="text-accent underline decoration-accent/60 underline-offset-2 hover:decoration-accent break-words">
    {children}<ArrowUpRight size={12} aria-hidden="true" className="ml-0.5 inline" />
  </Link>;
}

export function MemoryListLink() {
  const { t } = useTranslation("memory");
  return <Link className="text-xs text-accent hover:underline" to="/memory?tab=ltm">{t("recall.recordList")}</Link>;
}

export function MemoryRecordLink({ reference, children }: { reference: string | number; children?: ReactNode }) {
  const { t } = useTranslation("memory");
  const id = memoryRecordId(reference);
  return <MemorySourceLink to={id && memoryReferenceHref(`mem:${id}`)} label={t("recall.openRecord", { id })}>
    {children ?? (id ? `mem:${id}` : String(reference))}
  </MemorySourceLink>;
}

export function NoteSourceLink({ path, line, children }: { path: string; line?: number; children: ReactNode }) {
  const { t } = useTranslation("memory");
  const to = noteHref(path, line);
  return <MemorySourceLink to={to} label={t("recall.openNote", { path: line ? `${path}:${line}` : path })}>
    {children}
  </MemorySourceLink>;
}

export function MemoryTagLink({ tag, children }: { tag: string; children?: ReactNode }) {
  return <MemorySourceLink to={memoryTagHref(tag)}>{children ?? tag}</MemorySourceLink>;
}

export function CitingNoteLink({ location }: { location: string }) {
  const { t } = useTranslation("memory");
  const match = /^(.*):([1-9]\d*)$/.exec(location);
  return <NoteSourceLink path={match?.[1] ?? location} line={match ? Number(match[2]) : undefined}>
    {t("recall.viaNote", { path: location })}
  </NoteSourceLink>;
}
