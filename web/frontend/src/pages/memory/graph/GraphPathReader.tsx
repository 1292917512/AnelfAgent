import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { MemorySourceLink } from "@/components/common/MemorySourceLink";
import { Button } from "@/components/ui";
import { graphApi } from "@/lib/api";
import { memoryReferenceHref } from "@/lib/memory-navigation";
import type { GraphNode } from "@/lib/types";

export function GraphPathReader({ start, nodes }: { start: string; nodes: GraphNode[] }) {
  const { t } = useTranslation("memory");
  const [open, setOpen] = useState(false);
  const [end, setEnd] = useState("");
  const [verified, setVerified] = useState(true);
  const [target, setTarget] = useState<{ end: string; verified: boolean }>();
  const query = useQuery({
    queryKey: ["graphPath", start, target], enabled: open && Boolean(target),
    queryFn: ({ signal }) => graphApi.path(start, target!.end, target!.verified, signal).then(r => r.data),
    retry: false, throwOnError: false, gcTime: 0,
  });
  return <details className="rounded-md border border-border p-3 text-sm" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer font-medium">{t("navigation.graphPath")}</summary>
    {open && <><form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={event => {
      event.preventDefault();
      if (end && end !== start) setTarget({ end, verified });
    }}>
      <select aria-label={t("navigation.destination")} value={end} className="max-w-full rounded border border-border bg-card p-1"
        onChange={event => { setEnd(event.target.value); setTarget(undefined); }}>
        <option value="">{t("navigation.destination")}</option>
        {nodes.filter(node => node.node_key !== start).map(node =>
          <option key={node.node_key} value={node.node_key}>{node.label ? node.label + " · " : ""}{node.node_key}</option>)}
      </select>
      <label className="flex items-center gap-1"><input type="checkbox" checked={verified}
        onChange={event => { setVerified(event.target.checked); setTarget(undefined); }} />{t("navigation.verifiedOnly")}</label>
      <Button size="sm" type="submit" disabled={!end || query.isFetching}>{t("navigation.findPath")}</Button>
    </form>
    {target && query.isPending && <p role="status">{t("common:loading")}</p>}
    {target && query.isError && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
    {target && query.data && (query.data.found
      ? <ol className="mt-2 list-decimal space-y-1 pl-5">{query.data.references.map((ref, i) =>
        <li key={ref}><MemorySourceLink to={memoryReferenceHref(ref)}>{query.data.triples[i]}</MemorySourceLink></li>)}</ol>
      : <p className="mt-2 text-muted">{t("navigation.noPath")}</p>)}</>}
  </details>;
}
