import { lazy, Suspense, useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { connectionApi, databaseApi } from "@/lib/api";
import type { DbConnection, DbInfo } from "@/lib/types";
import { useSearchParams } from "react-router-dom";
import { useRouteTab } from "@/hooks/useRouteTab";
import { TablePicker } from "./TablePicker";
import { TabBar, type TabItem } from "@/components/common/TabBar";
import { ConfirmDialog, LoadingBlock, toast } from "@/components/ui";
import {
  Eye,
  FileCode2,
  HardDrive,
  Plus,
  TerminalSquare,
} from "lucide-react";
import { RowsPanel } from "./RowsPanel";
import { SchemaPanel } from "./SchemaPanel";
import { HealthCard } from "./HealthCard";
import { ConnectionDialog } from "./ConnectionDialog";
import { DatabaseCard } from "./DatabaseCard";
import { ManagedDatabaseCard } from "./ManagedDatabaseCard";

const QueryPanel = lazy(() => import("./QueryPanel").then((module) => ({ default: module.QueryPanel })));

type SubTab = "rows" | "schema" | "query";

export function DatabasePanel() {
  const { t } = useTranslation("data");
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const dbId = params.get("db");
  const requestedTable = params.get("table");
  const [includeShadow, setIncludeShadow] = useState(false);
  const [connDialog, setConnDialog] = useState<{ open: boolean; conn: DbConnection | null }>({
    open: false,
    conn: null,
  });
  const [deleteConnTarget, setDeleteConnTarget] = useState<DbInfo | null>(null);

  const { data: databases, isLoading: dbsLoading, isError: dbsError, refetch } = useQuery({
    queryKey: ["dbDatabases"],
    queryFn: () => databaseApi.databases().then((r) => r.data.items),
    // cognee 存储统计为后台快照制，首次计算完成前返回空值，轮询兜底自愈
    refetchInterval: 30000,
  });

  const { data: connections } = useQuery({
    queryKey: ["dbConnections"],
    queryFn: () => connectionApi.list().then((r) => r.data.items),
  });

  const deleteConnMut = useMutation({
    mutationFn: (connId: string) => connectionApi.remove(connId),
    onSuccess: () => {
      toast.success(t("conn.deleted"));
      queryClient.invalidateQueries({ queryKey: ["dbConnections"] });
      queryClient.invalidateQueries({ queryKey: ["dbDatabases"] });
      setDeleteConnTarget(null);
    },
    onError: () => toast.error(t("conn.deleteFailed")),
  });

  const localDbs = (databases ?? []).filter((d) => !d.external);
  const extDbs = (databases ?? []).filter((d) => d.external);

  const activeDb = databases?.find(db => db.id === dbId)?.id ?? localDbs.find(db => db.exists)?.id ?? null;
  const activeDbInfo = (databases ?? []).find((d) => d.id === activeDb) ?? null;
  const isExternal = activeDbInfo?.external ?? false;
  const canBrowse = !!activeDbInfo?.capabilities.includes("browse") && activeDbInfo.exists === true;
  const showHealth = !!activeDbInfo?.capabilities.includes("health") && activeDbInfo.exists === true;

  const { data: tables, isLoading: tablesLoading, error: tablesError, refetch: refreshTables } = useQuery({
    queryKey: ["dbTables", activeDb, includeShadow],
    queryFn: () => databaseApi.tables(activeDb!, includeShadow).then((r) => r.data.items),
    enabled: canBrowse, throwOnError: false,
  });

  const SUB_TABS: TabItem<SubTab>[] = [
    { key: "rows", label: t("db.tabRows"), icon: Eye },
    { key: "schema", label: t("db.tabSchema"), icon: FileCode2 },
    { key: "query", label: t("db.tabQuery"), icon: TerminalSquare },
  ];
  const availableTabs = SUB_TABS.filter((tab) => tab.key !== "query" || activeDbInfo?.capabilities.includes("query"));

  const [subTab, setSubTab] = useRouteTab(availableTabs.map(item => item.key), "rows", "view");
  const table = tables?.find(item => item.name === requestedTable)?.name ?? null;
  const selectDatabase = (id: string) => setParams(current => {
    const next = new URLSearchParams(current);
    next.set("db", id);
    next.delete("table");
    next.delete("view");
    return next;
  });
  const selectTable = (name: string) => setParams(current => {
    const next = new URLSearchParams(current);
    if (activeDb) next.set("db", activeDb);
    next.set("table", name);
    if (next.get("view") === "query") next.delete("view");
    return next;
  });

  if (dbsLoading) return <LoadingBlock label={t("common:loading")} />;

  const renderDbCard = (d: DbInfo) => {
    const connId = d.external ? d.id.slice(4) : null;
    const connMeta = connId ? connections?.find((c) => c.id === connId) : null;
    return <DatabaseCard key={d.id} database={d} active={activeDb === d.id}
      onSelect={() => selectDatabase(d.id)}
      onEdit={connMeta ? () => setConnDialog({ open: true, conn: connMeta }) : undefined}
      onDelete={connMeta ? () => setDeleteConnTarget(d) : undefined} />;
  };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[280px_1fr] gap-4">
      {dbsError && <div role="alert" className="lg:col-span-2 text-sm text-danger flex items-center gap-3">
        {t("db.loadFailed")} <button onClick={() => void refetch()} className="underline">{t("common:retry")}</button>
      </div>}
      {/* 左栏：库列表 + 表列表 */}
      <div className="min-w-0 space-y-3">
        {/* 本地库 */}
        <div className="space-y-2">
          <span className="text-xs font-semibold text-muted uppercase tracking-wider px-1">
            {t("db.localGroup")}
          </span>
          <div className="database-directory">{localDbs.map(renderDbCard)}</div>
        </div>

        {/* 外部连接 */}
        <div className="space-y-2">
          <div className="flex items-center justify-between px-1">
            <span className="text-xs font-semibold text-muted uppercase tracking-wider">
              {t("db.externalGroup")}
            </span>
            <button
              onClick={() => setConnDialog({ open: true, conn: null })}
              className="flex items-center gap-1 text-[11px] text-muted hover:text-accent transition-colors"
            >
              <Plus size={12} /> {t("conn.add")}
            </button>
          </div>
          {extDbs.length === 0 ? (
            <p className="text-[11px] text-muted px-1">{t("conn.empty")}</p>
          ) : (
            <div className="database-directory">{extDbs.map(renderDbCard)}</div>
          )}
        </div>

        {/* 表列表 */}
        {canBrowse && <TablePicker key={activeDb} tables={tables ?? []} selected={table} onSelect={selectTable}
          loading={tablesLoading} error={tablesError} retry={() => void refreshTables()}
          showShadow={includeShadow} onShadow={isExternal ? undefined : setIncludeShadow} />}
      </div>

      {/* 右侧内容区 */}
      <div className="min-w-0">
        {!activeDb ? (
          <div className="flex flex-col items-center justify-center py-16 text-muted">
            <HardDrive size={32} className="mb-2 opacity-40" />
            <p className="text-sm">{t("db.noDatabase")}</p>
          </div>
        ) : (
          <div className="space-y-3">
            {activeDbInfo?.managed_by && <ManagedDatabaseCard database={activeDbInfo} />}
            {showHealth && <HealthCard db={activeDb} />}
            {canBrowse ? <>
            <TabBar tabs={availableTabs} activeTab={subTab} onChange={setSubTab} />
            {subTab === "query" && activeDbInfo?.capabilities.includes("query") ? (
              <Suspense fallback={<LoadingBlock label={t("common:loading")} />}><QueryPanel key={activeDb} db={activeDb} /></Suspense>
            ) : !table ? (
              <p className="text-sm text-muted text-center py-10">{t("db.selectTable")}</p>
            ) : subTab === "rows" ? (
              <RowsPanel key={`${activeDb}.${table}`} db={activeDb} table={table} />
            ) : (
              <SchemaPanel key={`${activeDb}.${table}`} db={activeDb} table={table} />
            )}
            </> : !activeDbInfo?.managed_by && <p className="text-sm text-muted text-center py-10">{t("db.notCreated")}</p>}
          </div>
        )}
      </div>

      <ConnectionDialog
        key={connDialog.conn?.id ?? "new"}
        open={connDialog.open}
        connection={connDialog.conn}
        onClose={() => setConnDialog({ open: false, conn: null })}
      />
      <ConfirmDialog
        open={deleteConnTarget !== null}
        onClose={() => setDeleteConnTarget(null)}
        onConfirm={() => deleteConnTarget && deleteConnMut.mutate(deleteConnTarget.id.slice(4))}
        title={t("common:delete")}
        message={t("conn.deleteConfirm", { name: deleteConnTarget?.name ?? "" })}
        danger
        loading={deleteConnMut.isPending}
      />
    </div>
  );
}
