import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation } from "@tanstack/react-query";
import { Button, Input } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api";
import type { ChannelSettingsProps } from "@/lib/channel-plugins";
import { wecom } from "./api";
import type { Member } from "./types";

const ids = (v: unknown) => String(v || "").split(/[,，\s]+/).filter(Boolean);

export default function Contacts({ items, value, update, busy }: ChannelSettingsProps) {
  const { t } = useTranslation("channel-wecom");
  const [query, setQuery] = useState("");
  const search = useMutation({
    mutationFn: async (kind: "peer" | "room") => kind === "room" ? wecom.groups() : wecom.contacts(query.trim()),
    retry: false, gcTime: 0,
  });
  const groups = search.variables === "room";
  const results = search.data?.data;
  const field = (tag: string) => items.find(i => i.tag === tag);
  const target = field(groups ? "rooms" : "peers");
  const identity = field("identity");
  const name = field("name");
  const selected = target ? ids(value(target)) : [];
  const me = identity && value(identity);

  function chooseSelf(member: Member) {
    if (identity?.editable) update(identity, member.userid);
    if (name?.editable) update(name, member.name);
    if (target?.editable && selected.includes(member.userid)) {
      update(target, selected.filter(id => id !== member.userid).join(","));
    }
  }

  return <section className="min-w-0 space-y-2 text-sm">
    <h4 className="font-semibold text-heading">{t("scope")}</h4>
    <p className="text-xs text-muted">{t("myName")}</p>
    <form className="flex flex-wrap gap-2" onSubmit={event => {
      event.preventDefault();
      if (query.trim() && !search.isPending) search.mutate("peer");
    }}>
      <Input value={query} className="min-w-36 flex-1" maxLength={64} placeholder={t("query")}
        aria-label={t("query")} disabled={search.isPending}
        onChange={event => { setQuery(event.target.value); search.reset(); }} />
      <Button type="submit" size="sm" disabled={!query.trim() || search.isPending}>{t("search")}</Button>
      {field("rooms") && <Button type="button" size="sm" disabled={search.isPending}
        onClick={() => search.mutate("room")}>{t("recent")}</Button>}
    </form>
    {search.error && <p role="alert" className="text-danger">{apiErrorMessage(search.error, t("error"))}</p>}
    {results && <div className="max-h-56 space-y-1 overflow-auto">
      <p className="text-xs text-muted">{t(results.length ? "searchHint" : groups ? "noGroup" : "empty")}</p>
      {results.map(member => {
        const chosen = selected.includes(member.userid);
        return <div key={member.userid} className="flex flex-wrap items-center gap-2 rounded-lg border border-border p-2">
          <div className="min-w-0 flex-1">
            <div className="wrap-anywhere font-medium">{member.name}</div>
            <code className="select-all wrap-anywhere text-xs text-muted">{member.userid}</code>
          </div>
          {!groups && <Button size="sm" disabled={busy || !identity?.editable || me === member.userid}
            onClick={() => chooseSelf(member)}>{t(me === member.userid ? "chosen" : "me")}</Button>}
          {target && <Button size="sm" disabled={busy || !target.editable || chosen || me === member.userid}
            onClick={() => update(target, [...selected, member.userid].join(","))}>
            {t(chosen ? "chosen" : groups ? "addGroup" : "addPeer")}
          </Button>}
        </div>;
      })}
    </div>}
  </section>;
}
