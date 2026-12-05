import { useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowDownLeft, ArrowUpRight, ChevronRight, CloudDownload, FileDiff, GitBranch, GitCommitHorizontal, History, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui";
import { TabBar } from "@/components/common/TabBar";
import { Pagination } from "@/components/common/Pagination";
import { gitApi, statusKey, type GitCommit } from "./api";
import { GitErrorMessage, GitFiles } from "./GitFiles";
import { GitFileDetail } from "./GitFileDetail";
import { GitCommitDetail } from "./GitCommitDetail";

type Detail = { kind: "file"; path: string } | { kind: "commit"; commit: GitCommit };
type Tab = "files" | "versions";

function HistoryGroup({ label, base, tip, total, select }: { label: string; base: string; tip: string; total: number; select: (commit: GitCommit) => void }) {
  const { t, i18n } = useTranslation("devops");
  const [page, setPage] = useState(1);
  const size = 20;
  const commits = useQuery({ queryKey: ["project-git", "history", base, tip, page], enabled: total > 0,
    queryFn: ({ signal }) => gitApi.history(base, tip, (page - 1) * size, size, signal), staleTime: Infinity, throwOnError: false });
  if (!total) return null;
  return <section className="space-y-2">
    <h3 className="text-sm font-semibold text-heading">{label} <span className="text-muted">{total}</span></h3>
    {commits.isPending && <p role="status" className="text-sm text-muted">{t("common:loading")}</p>}
    {commits.error && <GitErrorMessage error={commits.error} retry={() => void commits.refetch()} />}
    {commits.data && <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
      {commits.data.map(commit => <li key={commit.oid}><button type="button" onClick={() => select(commit)} className="flex min-h-12 w-full items-center gap-3 px-3 py-2 text-left hover:bg-hover">
        <GitCommitHorizontal size={17} className="shrink-0 text-accent" /><span className="min-w-0 flex-1">
          <span className="block text-sm text-heading wrap-anywhere">{commit.subject || commit.oid.slice(0, 9)}</span>
          <span className="block text-xs text-muted"><code>{commit.oid.slice(0, 9)}</code> · {new Date(commit.timestamp * 1000).toLocaleDateString(i18n.language)}</span>
        </span><ChevronRight size={15} className="shrink-0 text-muted" /></button></li>)}
    </ul>}
    {total > size && <Pagination page={page} pageSize={size} total={total} onChange={setPage} />}
  </section>;
}

export default function ProjectGitPanel() {
  const { t, i18n } = useTranslation("devops");
  const client = useQueryClient();
  const [tab, setTab] = useState<Tab>("files");
  const [detail, setDetail] = useState<Detail | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const fallback = useRef<HTMLDivElement>(null);
  const [message, setMessage] = useState("");
  const [fetched, setFetched] = useState<{ ref: string | null; oid: string | null; time: number } | null>(null);
  const status = useQuery({ queryKey: statusKey, queryFn: ({ signal }) => gitApi.status(signal), staleTime: 0, gcTime: 0, throwOnError: false, retry: false });
  const fetch = useMutation({ mutationFn: gitApi.fetch, onSuccess: data => {
    client.setQueryData(statusKey, data);
    setFetched({ ref: data.upstream, oid: data.upstream_oid, time: Date.now() });
  } });
  const data = status.data;
  const head = data?.head;
  const rows = useMemo(() => (data?.changes ?? []).map(change => {
    const labels: string[] = [];
    if (change.special) labels.push(t("git.specialStatus"));
    else {
      if (change.index !== ".") labels.push(t("git.indexStatus", { kind: t(["git.kind." + change.index, "git.kind.M"]) }));
      if (change.worktree !== ".") labels.push(change.worktree === "?" ? t("git.untracked") : t("git.diskStatus", { kind: t(["git.kind." + change.worktree, "git.kind.M"]) }));
    }
    return { path: change.path, label: labels.join(" · ") };
  }), [data?.changes, t]);
  const open = (next: Detail) => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setMessage("");
    setDetail(next);
  };
  const back = () => {
    setDetail(null);
    requestAnimationFrame(() => (opener.current?.isConnected ? opener.current : fallback.current)?.focus({ preventScroll: true }));
  };
  const busy = status.isFetching || fetch.isPending;
  return <>
    <div ref={fallback} tabIndex={-1} hidden={detail !== null} className="space-y-4 outline-none">
      <div className="flex flex-wrap gap-2">
        <Button size="sm" className="min-h-10" loading={status.isFetching} disabled={busy} onClick={() => { setMessage(""); fetch.reset(); void status.refetch(); }}><RefreshCw size={14} />{t("git.refresh")}</Button>
        {data?.remote && <Button size="sm" className="min-h-10" loading={fetch.isPending} disabled={busy}
          onClick={() => { setMessage(""); fetch.mutate(); }}><CloudDownload size={15} />{t("git.fetch")}</Button>}
      </div>
      {status.error && <GitErrorMessage error={status.error} />}
      {fetch.error && <GitErrorMessage error={fetch.error} />}
      {message && <p role="status" className="text-sm text-accent wrap-anywhere">{message}</p>}
      {data && <>
        <div className="grid gap-3 sm:grid-cols-2">
          <section className="min-w-0 rounded-xl border border-border bg-elevated p-4">
            <h3 className="flex items-center gap-2 text-xs font-medium text-muted"><GitBranch size={15} />{t("git.local")}</h3>
            <p className="mt-2 font-semibold text-heading wrap-anywhere">{data.branch ?? t("git.detached")}</p>
            {head ? <button type="button" className="mt-1 block text-left text-sm leading-relaxed text-muted hover:text-accent wrap-anywhere" onClick={() => open({ kind: "commit", commit: head })}>
              <code className="mr-2 text-accent">{head.oid.slice(0, 9)}</code>{head.subject}</button>
              : <p className="mt-1 text-sm text-muted">{t("git.unborn")}</p>}
          </section>
          <section className="min-w-0 rounded-xl border border-border bg-card p-4">
            <h3 className="flex items-center gap-2 text-xs font-medium text-muted"><CloudDownload size={15} />{t(data.upstream && !data.remote ? "git.localTracking" : "git.upstream")}</h3>
            <p className="mt-2 font-semibold text-heading wrap-anywhere">{data.upstream ?? t("git.noUpstream")}</p>
            {data.upstream && <p aria-live="polite" className="mt-1 text-xs leading-relaxed text-muted"><code>{data.upstream_oid?.slice(0, 9)}</code> {fetched && fetched.ref === data.upstream && fetched.oid === data.upstream_oid
              ? t("git.checked", { time: new Date(fetched.time).toLocaleTimeString(i18n.language) }) : data.remote && t(data.upstream_oid ? "git.cached" : "git.missingRef")}</p>}
            {data.ahead !== null && data.behind !== null && <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted">
              <span className="inline-flex items-center gap-1"><ArrowUpRight size={14} />{t("git.ahead", { count: data.ahead })}</span>
              <span className="inline-flex items-center gap-1"><ArrowDownLeft size={14} />{t("git.behind", { count: data.behind })}</span>
            </div>}
          </section>
        </div>
        <TabBar<Tab> fill activeTab={tab} onChange={setTab} tabs={[
          { key: "files", label: t("git.changes"), count: rows.length, icon: FileDiff },
          { key: "versions", label: t("git.compare"), icon: History },
        ]} />
        {tab === "files" ? <GitFiles rows={rows} onSelect={path => open({ kind: "file", path })} empty={t("git.clean")} />
          : <div className="space-y-4">
            {!data.head || !data.upstream_oid || data.ahead === null || data.behind === null ? <p className="text-sm text-muted">{t("git.noComparison")}</p>
              : !data.ahead && !data.behind ? <p className="rounded-xl border border-dashed border-border p-5 text-sm text-muted">{t("git.inSync")}</p>
                : <>
                  <HistoryGroup key={"in" + data.head.oid + data.upstream_oid} label={t("git.incoming")} base={data.head.oid} tip={data.upstream_oid}
                    total={data.behind} select={commit => open({ kind: "commit", commit })} />
                  <HistoryGroup key={"out" + data.head.oid + data.upstream_oid} label={t("git.outgoing")} base={data.upstream_oid} tip={data.head.oid}
                    total={data.ahead} select={commit => open({ kind: "commit", commit })} />
                </>}
          </div>}
      </>}
    </div>
    {detail?.kind === "file" && <GitFileDetail key={detail.path} path={detail.path} back={back} onRestored={path => { setMessage(t("git.restored", { path })); back(); }} />}
    {detail?.kind === "commit" && <GitCommitDetail key={detail.commit.oid} commit={detail.commit} back={back} />}
  </>;
}
