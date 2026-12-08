import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import type { ChannelSettingsProps } from "@/lib/channel-plugins";
import { wecom } from "./api";
import type { Member } from "./types";

export function useEmployee({ items, value, update }: ChannelSettingsProps, revision: number) {
  const id = items.find(item => item.tag === "identity");
  const name = items.find(item => item.tag === "name");
  const currentId = id && String(value(id) || "").trim();
  const currentName = name && String(value(name) || "").trim();
  const lookup = useQuery({
    queryKey: ["wecom-employee", revision],
    queryFn: ({ signal }) => wecom.identity(signal),
    enabled: !!revision && !!id && !!name,
    retry: false, throwOnError: false, gcTime: 0, staleTime: Infinity,
  });
  const member = lookup.data;
  const conflict = !!member && !!currentId && currentId !== member.userid;
  const handled = useRef(0);

  // 每次授权或刷新只补一次空白草稿，异步结果不能覆盖手动编辑或其他账号。
  useEffect(() => {
    if (!member || !id || !name || handled.current === revision) return;
    handled.current = revision;
    if (conflict) return;
    if (id.editable && !currentId) update(id, member.userid);
    if (name.editable && !currentName && member.name) update(name, member.name);
  }, [member, id, name, revision, conflict, currentId, currentName, update]);

  function chooseSelf(person: Member) {
    if (!id?.editable) return;
    update(id, person.userid);
    if (name?.editable) update(name, person.name);
    const peers = items.find(item => item.tag === "peers");
    if (!peers?.editable) return;
    const selected = String(value(peers) || "").split(/[,，\s]+/).filter(Boolean);
    if (selected.includes(person.userid)) update(peers, selected.filter(key => key !== person.userid).join(","));
  }

  return { member, conflict, chooseSelf, loading: lookup.isFetching, failed: lookup.isError };
}
