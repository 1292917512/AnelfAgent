import { useMemo, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Plus, Save, RotateCcw, X } from "lucide-react";
import { personasApi } from "@/lib/api";
import type { PersonaData } from "@/lib/types";
import { useDraft } from "@/hooks/useDraft";
import { useUnsavedChanges } from "@/components/common/UnsavedChanges";
import { AsyncState, QueryError } from "@/components/common/AsyncState";
import { ResourceDetail } from "@/components/common/ResourceDirectory";
import { Card } from "@/components/common/Card";
import { Button, Input, Textarea } from "@/components/ui";

function parseTraits(text: string): string[] | null {
  try {
    const value: unknown = JSON.parse(text);
    return Array.isArray(value) && value.every((item): item is string => typeof item === "string") ? value : null;
  } catch { return null; }
}

export function PersonaEditor({ personaKey, onBack }: { personaKey: string; onBack: () => void }) {
  const { t } = useTranslation("personas");
  const query = useQuery({ queryKey: ["personaConfig", personaKey], queryFn: () => personasApi.get(personaKey).then(r => r.data), throwOnError: false });
  return <ResourceDetail title={query.data?.name || personaKey} meta={query.data?.name && query.data.name !== personaKey ? personaKey : undefined}
    backLabel={t("title")} onBack={onBack}><AsyncState pending={query.isPending} error={query.error} retry={() => void query.refetch()}>
    {query.data && <Editor personaKey={personaKey} data={query.data} />}
  </AsyncState></ResourceDetail>;
}

function Editor({ personaKey, data }: { personaKey: string; data: PersonaData }) {
  const { t } = useTranslation(["personas", "common"]);
  const client = useQueryClient();
  const source = useMemo(() => ({ name: data.name ?? "", description: data.description ?? "", personality: data.personality ?? [] }), [data]);
  const draft = useDraft(source);
  const [raw, setRaw] = useState<string | null>(null);
  const [invalid, setInvalid] = useState(false);
  const jsonMode = raw !== null;
  const rawBaseline = useMemo(() => jsonMode ? JSON.stringify(draft.values.personality, null, 2) : "", [jsonMode, draft.values.personality]);
  const dirty = draft.dirty || (raw !== null && raw !== rawBaseline);
  useUnsavedChanges(dirty);
  const save = useMutation({
    mutationFn: (submitted: typeof source) => personasApi.save(personaKey, { ...data, ...submitted }),
    onSuccess: (_response, submitted) => {
      client.setQueryData<PersonaData>(["personaConfig", personaKey], { ...data, ...submitted });
      draft.reset();
      if (raw !== null) setRaw(JSON.stringify(submitted.personality, null, 2));
      void client.invalidateQueries({ queryKey: ["personas"] });
    },
  });
  const traits = () => raw === null ? draft.values.personality : parseTraits(raw);
  const submit = () => {
    const personality = traits();
    setInvalid(!personality);
    if (personality && dirty && !save.isPending) save.mutate({ ...draft.values, personality });
  };
  const changeMode = () => {
    if (raw === null) { setRaw(JSON.stringify(draft.values.personality, null, 2)); return; }
    const values = traits();
    setInvalid(!values);
    if (values) { draft.update("personality", values); setRaw(null); }
  };
  return <form className="space-y-4" onSubmit={e => { e.preventDefault(); submit(); }}>
    <fieldset disabled={save.isPending} className="min-w-0 space-y-4">
      <Card><div className="grid gap-4">
        <label className="space-y-1 text-sm"><span>{t("nameLabel")}</span><Input value={draft.values.name} onChange={e => draft.update("name", e.target.value)} /></label>
        <label className="space-y-1 text-sm"><span>{t("descriptionLabel")}</span>
          <Textarea rows={3} value={draft.values.description} onChange={e => draft.update("description", e.target.value)} /></label>
      </div></Card>
      <Card title={t("traits")} actions={<Button size="sm" onClick={changeMode}>{t(raw === null ? "editJson" : "editText")}</Button>}>
        {raw === null ? <div className="space-y-3">
          {draft.values.personality.map((value, index) => <div key={index} className="flex items-start gap-2">
            <label className="min-w-0 flex-1 space-y-1"><span className="text-xs font-medium text-muted">{t("trait", { index: index + 1 })}</span>
              <Textarea rows={Math.min(12, Math.max(3, value.split("\n").length))} className="resize-y leading-relaxed" value={value}
                onChange={e => draft.update("personality", draft.values.personality.map((old, i) => i === index ? e.target.value : old))} /></label>
            <Button size="icon" variant="ghost" className="mt-5" title={t("removeTrait", { index: index + 1 })}
              onClick={() => draft.update("personality", draft.values.personality.filter((_, i) => i !== index))}><X size={15} /></Button>
          </div>)}
          <Button size="sm" onClick={() => draft.update("personality", [...draft.values.personality, ""])}><Plus size={15} />{t("addTrait")}</Button>
        </div> : <label className="block space-y-2 text-sm"><span>{t("personalityLabel")}</span>
          <Textarea rows={14} className="font-mono" spellCheck={false} aria-invalid={invalid} value={raw} onChange={e => { setRaw(e.target.value); setInvalid(false); }} /></label>}
        {invalid && <p role="alert" className="mt-2 text-sm text-danger">{t("invalidPersonality")}</p>}
      </Card>
    </fieldset>
    {save.isError && <QueryError compact error={save.error} title={t("common:requestFailed")} />}
    <div className="resource-savebar">
      <span role="status" className="mr-auto text-xs text-muted">{dirty ? t("common:unsavedChanges") : save.isSuccess ? t("common:saved") : ""}</span>
      <Button disabled={!dirty || save.isPending} onClick={() => { draft.reset(); setRaw(null); setInvalid(false); save.reset(); }}><RotateCcw size={14} />{t("common:reset")}</Button>
      <Button variant="primary" type="submit" disabled={!dirty} loading={save.isPending}><Save size={14} />{t("common:save")}</Button>
    </div>
  </form>;
}
