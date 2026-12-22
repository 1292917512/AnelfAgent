import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { memoryApi } from "@/lib/api";
import { apiErrorMessage, isApiConflict } from "@/lib/api/client";
import type { EntityProfile } from "@/lib/types";
import { RevisionReview } from "./RevisionReview";

export function ProfileEditor({ entity, onDeleted }: { entity: EntityProfile; onDeleted: () => void }) {
  const { t } = useTranslation("memory");
  const client = useQueryClient();
  const [draft, setDraft] = useState<{ content: string; revision: string } | null>(null);
  const [pendingSync, setPendingSync] = useState(false);
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["entities"] });
    client.invalidateQueries({ queryKey: ["profileTimeline"] });
    client.invalidateQueries({ queryKey: ["ltmPaginated"] });
    client.invalidateQueries({ queryKey: ["ltmSearch"] });
    client.invalidateQueries({ queryKey: ["memoryTimeline"] });
  };
  const save = useMutation({
    mutationFn: (value: { content: string; revision: string }) => memoryApi.entities.save(entity.scope_type, entity.scope_id, value.content, value.revision),
    onSuccess: ({ data }, submitted) => {
      client.setQueryData<EntityProfile[]>(["entities"], current => current?.map(profile =>
        profile.scope_type === entity.scope_type && profile.scope_id === entity.scope_id && profile.revision === submitted.revision
          ? { ...profile, revision: data.revision, personality: submitted.content.trim() }
          : profile));
      setDraft(current => current && current.content !== submitted.content
        ? { ...current, revision: data.revision } : null);
      setPendingSync(!data.synced);
      refresh();
    },
    onError: refresh,
  });
  const remove = useMutation({
    mutationFn: () => memoryApi.entities.delete(entity.scope_type, entity.scope_id, entity.revision),
    onSuccess: () => { refresh(); onDeleted(); },
  });
  const stale = draft !== null && draft.revision !== entity.revision;
  const error = remove.error ?? (stale && isApiConflict(save.error) ? null : save.error);
  return <div className="space-y-3">
    <div className="flex justify-end gap-3 text-xs">
      <button className="text-accent" disabled={save.isPending || remove.isPending} onClick={() => {
        save.reset(); remove.reset(); setDraft(draft ? null : { content: entity.personality, revision: entity.revision });
      }}>{t(draft ? "common:cancel" : "common:edit")}</button>
      <button className="text-danger" disabled={save.isPending || remove.isPending} onClick={() => remove.mutate()}>{t("common:delete")}</button>
    </div>
    {pendingSync && <p role="status" className="text-sm text-warn">{t("profileSavedPending")}</p>}
    {error && <p role="alert" className="text-sm text-danger">{apiErrorMessage(error, t("profileSaveFailed"))}</p>}
    {draft ? <>
      <textarea aria-label={t("entityProfile")} value={draft.content} rows={14} disabled={remove.isPending}
        onChange={event => {
          const content = event.target.value;
          setDraft(current => current && { ...current, content });
        }}
        className="w-full bg-card border border-input rounded-md px-3 py-2 text-sm outline-none focus:border-ring resize-y font-mono" />
      {stale && <RevisionReview message={t("profileDraftStale")}
        content={entity.personality} label={t("noteUseRevision")} disabled={save.isPending || remove.isPending}
        onAccept={() => { setDraft({ ...draft, revision: entity.revision }); save.reset(); }} />}
      <button className="px-3 py-1.5 text-xs rounded-md bg-accent text-primary-foreground disabled:opacity-40"
        disabled={save.isPending || remove.isPending || !draft.content.trim() || stale}
        onClick={() => save.mutate(draft)}>{t("common:save")}</button>
    </> : <pre className="max-h-96 overflow-y-auto text-sm whitespace-pre-wrap break-words font-sans leading-relaxed">{entity.personality || t("noEntityProfile")}</pre>}
  </div>;
}
