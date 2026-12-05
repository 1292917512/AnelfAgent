import { useRef, useState } from "react";
import { skipToken, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { DiffView } from "@/components/common/DiffView";
import { ResourceDetail } from "@/components/common/ResourceDirectory";
import { gitApi, type GitCommit } from "./api";
import { GitErrorMessage, GitFiles } from "./GitFiles";

export function GitCommitDetail({ commit, back }: { commit: GitCommit; back: () => void }) {
  const { t, i18n } = useTranslation("devops");
  const [path, setPath] = useState<string | null>(null);
  const trigger = useRef<HTMLElement | null>(null);
  const files = useQuery({ queryKey: ["project-git", "files", commit.oid], queryFn: ({ signal }) => gitApi.files(commit.oid, signal),
    staleTime: Infinity, throwOnError: false });
  const patch = useQuery({ queryKey: ["project-git", "patch", commit.oid, path],
    queryFn: path === null ? skipToken : ({ signal }) => gitApi.patch(commit.oid, path, signal), staleTime: Infinity, gcTime: 0, throwOnError: false });
  const date = new Date(commit.timestamp * 1000).toLocaleString(i18n.language);
  return <>
    <div hidden={path !== null}>
      <ResourceDetail title={commit.subject || commit.oid.slice(0, 9)} backLabel={t("git.backVersions")} onBack={back}
        meta={<><code className="break-all">{commit.oid}</code><span className="block">{date}</span></>}>
        {files.isPending && <p role="status">{t("common:loading")}</p>}
        {files.error && <GitErrorMessage error={files.error} retry={() => void files.refetch()} />}
        {files.data && <GitFiles rows={files.data.map(file => ({ path: file.path, label: t(["git.kind." + file.status, "git.kind.M"]) }))}
          onSelect={value => { trigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; setPath(value); }}
          empty={t("git.emptyCommit")} />}
      </ResourceDetail>
    </div>
    {path !== null && <ResourceDetail title={path} backLabel={t("git.backCommit")} meta={commit.oid.slice(0, 9)}
      onBack={() => { setPath(null); requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true })); }}>
      {patch.isPending && <p role="status">{t("common:loading")}</p>}
      {patch.error && <GitErrorMessage error={patch.error} retry={() => void patch.refetch()} />}
      {patch.data && <DiffView path={path} {...patch.data} />}
    </ResourceDetail>}
  </>;
}
