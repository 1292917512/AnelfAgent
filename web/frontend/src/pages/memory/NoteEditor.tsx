import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { MemoryNavigationPanel } from "@/components/common/MemoryNavigationPanel";
import { MemoryRecordLink, NoteSourceLink } from "@/components/common/MemorySourceLink";
import { Save, RotateCcw } from "lucide-react";
import { memoryApi } from "@/lib/api";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import type { NoteSnapshot } from "@/lib/types";
import { apiErrorMessage } from "@/lib/api/client";
import { useUnsavedChanges } from "@/components/common/UnsavedChanges";
import { AsyncState } from "@/components/common/AsyncState";
import { Card } from "@/components/common/Card";
import { Button, Textarea } from "@/components/ui";

export const MAIN_NOTE_PATH = "memory/memory.md";
type EditorProps = { path: string; title?: string; hint?: string; placeholder?: string };

export function NoteEditor(props: EditorProps) {
  const { path } = props;
  const { hash } = useLocation();
  const line = Number(/^#L([1-9]\d*)$/.exec(hash)?.[1]);
  const query = useQuery({
    queryKey: ["note-content", path],
    queryFn: () => (path === MAIN_NOTE_PATH ? memoryApi.notes.read() : memoryApi.files.read(path)).then((r) => r.data),
    throwOnError: false,
  });
  return <AsyncState pending={query.isPending} error={!query.data ? query.error : undefined} retry={() => void query.refetch()}>
    {query.data && <div className="min-w-0 space-y-3">
      {Number.isSafeInteger(line) && <ReferencedLine line={line} content={query.data.content} />}
      <Editor key={path} {...props} source={query.data} />
      <MemoryNavigationPanel key={path + query.data.revision} reference={path} />
    </div>}
  </AsyncState>;
}

function ReferencedLine({ line, content }: { line: number; content: string }) {
  const { t } = useTranslation("memory");
  const text = content ? content.split("\n", line)[line - 1] : undefined;
  return <Card title={t("recall.noteLine", { line })}>
    {text === undefined ? <p className="text-sm text-muted">{t("recall.lineMissing")}</p>
      : <pre className="whitespace-pre-wrap break-words border-l-2 border-accent pl-3 text-sm">{text || t("recall.emptyLine")}</pre>}
  </Card>;
}

function Editor({ path, source, title, hint, placeholder }: EditorProps & { source: NoteSnapshot }) {
  const { t } = useTranslation("memory");
  const client = useQueryClient();
  const [draft, setDraft] = useState<NoteSnapshot | null>(null);
  const stale = draft !== null && draft.revision !== source.revision;
  useUnsavedChanges(draft !== null);
  const save = useMutation({
    mutationFn: (value: NoteSnapshot) => path === MAIN_NOTE_PATH
      ? memoryApi.notes.write(value.content, value.revision)
      : memoryApi.files.write(path, value.content, value.revision),
    onSuccess: ({ data }, submitted) => {
      client.setQueryData(["note-content", path], { content: submitted.content, revision: data.revision });
      if (source.conclusions?.length || submitted.content.includes("> [type:conclusion]")) {
        void client.invalidateQueries({ queryKey: ["note-content", path] });
      }
      setDraft(null);
      void client.invalidateQueries({ queryKey: ["memoryFiles"] });
      void client.invalidateQueries({ queryKey: ["notes"] });
      void client.invalidateQueries({ queryKey: ["memoryNavigation"] });
    },
    onError: () => { void client.invalidateQueries({ queryKey: ["note-content", path] }); },
  });
  return <Card title={title ?? (path === MAIN_NOTE_PATH ? t("mainNote") : path.replace(/^memory\//, ""))} actions={
    <div className="flex items-center gap-2">
      <Button size="icon" title={t("common:reset")} onClick={() => { setDraft(null); save.reset(); }} disabled={!draft || save.isPending}><RotateCcw size={14} /></Button>
      <Button variant="primary" size="sm" loading={save.isPending} disabled={!draft || !draft.revision || stale}
        onClick={() => draft && save.mutate(draft)}><Save size={14} />{t("common:save")}</Button>
    </div>
  }>
    {!draft && !!source.conclusions?.length && <ul aria-label={t("navigation.conclusions")} className="mb-2 text-sm">
      {source.conclusions.map(row => <li key={row.line} className={row.status === "current" ? "text-muted" : "text-warning"}>
        <NoteSourceLink path={path} line={row.line}>L{row.line}</NoteSourceLink>{" · "}
        {t(`navigation.conclusionState.${row.status}`)}
        {row.review_references?.map(ref => <span key={ref}> · <MemoryRecordLink reference={ref} /></span>)}
      </li>)}
    </ul>}
    <Textarea aria-label={path} value={draft?.content ?? source.content} placeholder={placeholder} disabled={save.isPending}
      onChange={(event) => {
        const content = event.target.value;
        setDraft(content === source.content ? null : { content, revision: draft?.revision ?? source.revision });
      }}
      rows={20} className="w-full min-h-[45vh] resize-y font-mono text-sm leading-relaxed" />
    {save.error && <p role="alert" className="text-sm text-danger">{apiErrorMessage(save.error, t("common:requestFailed"))}</p>}
    {stale && <div className="mt-2 space-y-2 text-sm">
      <p className="text-warning">{t("noteConflict")}</p>
      <pre className="max-h-48 overflow-auto whitespace-pre-wrap">{source.content || t("noteEmpty")}</pre>
      <Button size="sm" onClick={() => { setDraft({ ...draft, revision: source.revision }); save.reset(); }}>{t("noteUseRevision")}</Button>
    </div>}
    <p className="mt-2 text-xs text-muted" role="status">{draft ? t("common:unsavedChanges") : save.isSuccess ? t("common:saved") : path}</p>
    {hint && <p className="mt-2 text-xs text-muted">{hint}</p>}
  </Card>;
}
