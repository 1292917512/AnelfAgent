import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Undo2 } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button, ConfirmDialog } from "@/components/ui";
import { DiffView } from "@/components/common/DiffView";
import { ResourceDetail } from "@/components/common/ResourceDirectory";
import { workspaceFileId } from "@/lib/workspace-file";
import { notifyFileChange } from "@/pages/chat/filetree/notify-file-change";
import { useFileEditorStore } from "@/stores/file-editor-store";
import { gitApi, statusKey, type GitPreview, type RestoreTarget } from "./api";
import { GitErrorMessage } from "./GitFiles";

interface Selection { target: RestoreTarget; preview: GitPreview }

export function GitFileDetail({ path, back, onRestored }: { path: string; back: () => void; onRestored: (path: string) => void }) {
  const { t } = useTranslation("devops");
  const client = useQueryClient();
  const [confirmation, setConfirmation] = useState<Selection | null>(null);
  const query = useQuery({ queryKey: ["project-git", "preview", path], queryFn: ({ signal }) => gitApi.preview(path, signal),
    staleTime: 0, gcTime: 0, throwOnError: false, retry: false });
  const id = workspaceFileId({ root: "project", path });
  const dirty = useFileEditorStore(state => {
    const tab = state.tabs.get(id);
    return Boolean(tab && tab.draft !== tab.file.content);
  });
  const restore = useMutation({
    mutationFn: ({ target, preview }: Selection) => gitApi.restore(path, target, preview.version),
    onSuccess: ({ exists, refresh_dir }) => {
      notifyFileChange({ path, root: "project" }, exists, refresh_dir);
      void client.invalidateQueries({ queryKey: statusKey });
      onRestored(path);
    },
    onSettled: () => setConfirmation(null),
  });
  const { data } = query;
  const retry = () => { restore.reset(); void query.refetch(); };
  return <ResourceDetail title={path} backLabel={t("git.backChanges")} onBack={back}>
    {query.isPending && <p role="status" className="text-sm text-muted">{t("common:loading")}</p>}
    {query.error && <GitErrorMessage error={query.error} retry={retry} />}
    {restore.error && <GitErrorMessage error={restore.error} retry={retry} />}
    {data && <>
      {data.staged && <section className="space-y-2"><h3 className="text-sm font-semibold text-heading">{t("git.staged")}</h3><DiffView path={path} {...data.staged} /></section>}
      {data.unstaged && <section className="space-y-2"><h3 className="text-sm font-semibold text-heading">{t("git.unstaged")}</h3><DiffView path={path} {...data.unstaged} /></section>}
      {data.targets.length ? <div className="space-y-2 border-t border-border pt-3">
        {dirty && <p role="status" className="text-sm text-muted">{t("git.unsavedDraft")}</p>}
        <div className="flex flex-wrap gap-2">
          {data.targets.filter(target => target === "head" || data.staged || !data.head).map(target =>
            <Button key={target} disabled={dirty || query.isFetching || !!restore.error || !!query.error || restore.isPending}
              onClick={() => setConfirmation({ target, preview: data })}>
              <Undo2 size={15} />{t(target === "head" ? "git.restoreHead" : "git.restoreIndex")}</Button>)}
        </div>
      </div> : <p className="text-sm text-muted">{t(data.change.special ? "git.special" : data.change.worktree === "?" ? "git.untrackedInfo" : "git.noBase")}</p>}
    </>}
    <ConfirmDialog open={confirmation !== null} danger loading={restore.isPending} onClose={() => setConfirmation(null)}
      onConfirm={() => { if (confirmation && !dirty && !restore.isPending) restore.mutate(confirmation); else setConfirmation(null); }}
      title={t("git.confirm")} confirmText={t("git.restore")}
      message={confirmation && t(confirmation.target === "index" ? "git.confirmIndex" : confirmation.preview.removes_file ? "git.confirmRemove" : "git.confirmHead",
        { path, oid: confirmation.preview.head?.slice(0, 9) })} />
  </ResourceDetail>;
}
