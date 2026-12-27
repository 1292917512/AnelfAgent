import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { systemApi } from "@/lib/api";
import type { PipMirrorInfo } from "@/lib/types";
import { Card } from "@/components/common/Card";
import { Input, LoadingBlock } from "@/components/ui";
import { InfoRow } from "./shared";

function mirrorHost(mirror?: PipMirrorInfo) {
  if (!mirror?.current_mirror) return "—";
  if (!mirror.index_url) return !mirror.index_source || mirror.index_source === "default" ? "pypi.org" : "—";
  try {
    return new URL(mirror.index_url.trim().replace(/^['"]|['"]$/g, "")).host || "—";
  } catch {
    return "—";
  }
}

const pathRow = "md:col-span-2 [&>span:last-child]:whitespace-normal [&>span:last-child]:break-all";
const packageKey = (name: string) => name.toLowerCase().replace(/[-_.]+/g, "-");

/** Python 环境、解释器与当前环境的包清单。 */
export function PythonPanel() {
  const { t } = useTranslation("settings");
  const [search, setSearch] = useState("");
  const status = useQuery({
    queryKey: ["pythonStatus"],
    queryFn: () => systemApi.python().then((r) => r.data),
  });
  const packages = useQuery({
    queryKey: ["pythonPackages"],
    queryFn: () => systemApi.pythonPackages().then((r) => r.data),
  });
  const python = status.data?.current_python;
  const { data: mirror } = useQuery({
    queryKey: ["pipMirror"],
    queryFn: () => systemApi.pipMirror().then((r) => r.data),
    enabled: python?.pip_available === true,
  });

  const needle = packageKey(search.trim());
  const installed = packages.data ?? [];
  const visible = needle ? installed.filter((p) => packageKey(p.name).includes(needle)) : installed;
  const version = (available: boolean, value?: string | null) =>
    available ? value || t("installed") : t("notInstalled");

  return (
    <div className="space-y-4">
      <Card title={t("pythonEnvStatus")}>
        {status.isPending ? <LoadingBlock /> : python?.python_path ? (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <InfoRow label={t("tabs.python")} value={python.python_version} />
            <InfoRow label={t("pythonManager")} value={python.managed_by} />
            <InfoRow label={t("pythonInterpreter")} value={python.python_path} className={pathRow} />
            <InfoRow label={t("virtualEnv")} className={pathRow}
              value={python.venv_active ? python.venv_path || t("common:enabled") : t("systemEnv")} />
            {python.site_packages && <InfoRow label={t("pythonPackagesPath")} value={python.site_packages} className={pathRow} />}
            {status.data?.uv_info && <InfoRow label="uv" value={version(status.data.uv_info.installed, status.data.uv_info.version)} />}
            <InfoRow label="pip" value={version(python.pip_available, python.pip_version)} />
            {python.pip_available && <InfoRow label={t("pipMirror")} className={pathRow}
              value={mirror?.index_disabled ? t("common:disabled") : mirrorHost(mirror)} />}
            {status.data?.conda_info?.installed && <InfoRow label="Conda" value={status.data.conda_info.version || t("installed")} />}
          </div>
        ) : <p role="alert" className="text-sm text-muted">{t("pythonLoadFailed")}</p>}
      </Card>
      <Card title={t("installedPackages")}
        subtitle={packages.data && (needle
          ? t("packageMatches", { count: visible.length, total: installed.length })
          : t("nPackages", { count: installed.length }))}
        actions={<Input type="search" aria-label={t("packageSearch")} placeholder={t("packageSearch")}
          value={search} onChange={(event) => setSearch(event.target.value)} />}>
        {packages.isPending ? <LoadingBlock /> : !packages.data ? (
          <p role="alert" className="text-sm text-muted">{t("packagesLoadFailed")}</p>
        ) : visible.length ? (
          <ul className="max-h-80 overflow-y-auto space-y-1" aria-label={t("installedPackages")}>
            {visible.map((p) => (
              <li key={p.name} className="flex items-center justify-between gap-3 py-1.5 px-3 rounded-sm hover:bg-hover">
                <span className="text-sm text-foreground break-all">{p.name}</span>
                <span className="text-xs text-muted font-mono break-all">{p.version}</span>
              </li>
            ))}
          </ul>
        ) : <p role="status" className="text-sm text-muted">{t(needle ? "packageNoMatch" : "packageEmpty")}</p>}
      </Card>
    </div>
  );
}
