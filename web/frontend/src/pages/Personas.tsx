import { lazy, Suspense, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { personasApi } from "@/lib/api";
import { PageContainer, PageIntro } from "@/components/common/PageContainer";
import { AsyncState, PageSkeleton, QueryError } from "@/components/common/AsyncState";
import { ListToolbar } from "@/components/common/ListToolbar";
import { ResourceCard, PagedResourceGrid } from "@/components/common/ResourceDirectory";
import { useDetailSelection } from "@/hooks/useDetailSelection";
import { Button, EmptyState, Input, ConfirmDialog } from "@/components/ui";
import { Plus, Trash2, Star, UserRound } from "lucide-react";
const PersonaEditor = lazy(() => import("./personas/PersonaEditor").then(m => ({ default: m.PersonaEditor })));

export default function Personas() {
  const { t } = useTranslation(["personas", "common"]);
  const client = useQueryClient();
  const detail = useDetailSelection("persona");
  const [newKey, setNewKey] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [deleting, setDeleting] = useState<string | null>(null);
  const personas = useQuery({ queryKey: ["personas"], queryFn: () => personasApi.list().then(r => r.data), enabled: !detail.selected, throwOnError: false });
  const { data: active } = useQuery({ queryKey: ["activePersona"], queryFn: () => personasApi.active().then(r => r.data.active), enabled: !detail.selected });
  const create = useMutation({ mutationFn: personasApi.create,
    onSuccess: (_data, key) => { void client.invalidateQueries({ queryKey: ["personas"] }); setNewKey(""); detail.open(key); } });
  const remove = useMutation({ mutationFn: personasApi.remove,
    onSuccess: () => { void client.invalidateQueries({ queryKey: ["personas"] }); setDeleting(null); } });
  const activate = useMutation({ mutationFn: personasApi.activate,
    onSuccess: () => client.invalidateQueries({ queryKey: ["activePersona"] }) });
  const needle = search.trim().toLowerCase();
  const matches = (personas.data ?? []).filter(p => [p.key, p.name, p.description].join(" ").toLowerCase().includes(needle));
  if (detail.selected) return <PageContainer><Suspense fallback={<PageSkeleton />}>
    <PersonaEditor key={detail.selected} personaKey={detail.selected} onBack={detail.close} />
  </Suspense></PageContainer>;
  return <PageContainer>
    <PageIntro />
    <ListToolbar search={search} onSearch={value => { setSearch(value); setPage(1); }} count={personas.data && matches.length}>
      <form className="flex min-w-0 flex-wrap gap-2" onSubmit={event => {
        event.preventDefault(); if (newKey.trim() && !create.isPending) create.mutate(newKey.trim());
      }}>
        <Input value={newKey} onChange={e => setNewKey(e.target.value)} aria-label={t("newPersonaKey")} placeholder={t("newPersonaKey")} className="min-w-28 flex-1" />
        <Button type="submit" variant="primary" disabled={!newKey.trim()} loading={create.isPending}><Plus size={16} />{t("createNew")}</Button>
      </form>
    </ListToolbar>
    {(create.error || activate.error) && <QueryError compact error={create.error || activate.error} />}
    <AsyncState pending={personas.isPending} error={!personas.data ? personas.error : undefined} retry={() => void personas.refetch()}>
      {!matches.length && <EmptyState icon={UserRound} title={t("common:noMatches")} />}
      <PagedResourceGrid items={matches} page={page} onPage={setPage}>{p => <ResourceCard key={p.key} id={p.key} icon={UserRound} title={p.name || p.key}
        description={p.description} onOpen={() => detail.open(p.key)} meta={p.key === active ? t("activePersona") : p.key}
        actions={<>
          <Button size="icon" variant="ghost" title={t("activate")} disabled={p.key === active || activate.isPending} onClick={() => activate.mutate(p.key)}>
            <Star size={15} className={p.key === active ? "fill-warn text-warn" : ""} /></Button>
          <Button size="icon" variant="ghost" title={t("common:delete")} disabled={p.key === active} onClick={() => { remove.reset(); setDeleting(p.key); }}><Trash2 size={15} /></Button>
        </>} />}</PagedResourceGrid>
    </AsyncState>
    <ConfirmDialog open={deleting !== null} title={t("common:delete")} message={<>{t("confirmDelete", { name: deleting })}{remove.error && <QueryError compact error={remove.error} />}</>}
      danger loading={remove.isPending} onClose={() => setDeleting(null)} onConfirm={() => { if (deleting) remove.mutate(deleting); }} />
  </PageContainer>;
}
