import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { Check, X } from "lucide-react";
import { systemApi } from "@/lib/api";
import { Card } from "@/components/common/Card";
import { StatCard } from "@/components/common/StatCard";
import { LoadingBlock } from "@/components/ui";
import { InfoRow, PathRow } from "./shared";

/** 系统信息面板：OS / CPU / 内存 / Python 环境 / 开发工具 */
export function SystemPanel() {
  const { t } = useTranslation("settings");
  const { data, isLoading } = useQuery({
    queryKey: ["systemInfo"],
    queryFn: () => systemApi.info().then((r) => r.data),
  });

  if (isLoading) return (
    <div className="space-y-4">
      <Card><LoadingBlock /></Card>
    </div>
  );

  if (!data?.system) return <p role="alert" className="text-sm text-muted">{t("common:loadFailed")}</p>;
  const { system: sys, python: py, tools = [] } = data;
  const installed = tools.filter((tool) => tool.installed).length;

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <StatCard label={t("os")} value={`${sys.os} ${sys.os_release}`} />
        <StatCard label={t("architecture")} value={sys.architecture} />
        {sys.cpu_logical && <StatCard label={t("cpu")}
          value={sys.cpu_physical ? `${sys.cpu_physical}C / ${sys.cpu_logical}T` : `${sys.cpu_logical}T`} />}
        {sys.memory_total_gb != null && sys.memory_used_gb != null &&
          <StatCard label={t("memoryLabel")} value={`${sys.memory_used_gb} / ${sys.memory_total_gb} GB`} />}
      </div>
      <Card title={t("systemDetails")}>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <InfoRow label={t("processor")} value={sys.processor} />
          <InfoRow label={t("user")} value={sys.user} />
          <PathRow label={t("homeDir")} value={sys.home} />
          {sys.command_shell && <InfoRow label={t("commandShell")} value={sys.command_shell} />}
          {sys.terminal_shell !== undefined && <InfoRow label={t("terminalShell")}
            value={sys.terminal_shell || t("common:unavailable")} />}
          {sys.shell && <InfoRow label={t("hostShell")} value={sys.shell} />}
          {sys.disk_total_gb != null && sys.disk_used_gb != null ? (
            <InfoRow label={t("disk")} value={`${sys.disk_used_gb} / ${sys.disk_total_gb} GB`} />
          ) : null}
        </div>
      </Card>

      {py && (
        <Card title={t("pythonEnv")}>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <InfoRow label={t("version")} value={py.version} />
            <InfoRow label={t("implementation")} value={py.implementation} />
            <PathRow label={t("path")} value={py.executable} />
            <PathRow label={t("virtualEnv")} value={py.in_venv ? py.venv_path || "—" : t("systemEnv")} />
          </div>
        </Card>
      )}

      <Card title={t("devTools")} subtitle={`${installed} ${t("installed")} / ${tools.length - installed} ${t("notInstalled")}`}>
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-2">
          {tools.map((tool) => (
            <div key={tool.name} className="flex items-center gap-2 p-2.5 rounded-md bg-elevated border border-border">
              {tool.installed
                ? <Check size={14} className="text-ok flex-shrink-0" />
                : <X size={14} className="text-muted flex-shrink-0" />}
              <div className="min-w-0">
                <p className="text-sm font-medium text-heading">{tool.name}</p>
                {tool.version && <p className="text-[11px] text-muted truncate" title={tool.version}>{tool.version}</p>}
                {tool.path && (
                  <details className="text-xs text-muted">
                    <summary className="cursor-pointer text-accent">{t("path")}</summary>
                    <code className="break-all">{tool.path}</code>
                  </details>
                )}
                {tool.install_url && (
                  <a href={tool.install_url} target="_blank" rel="noreferrer" className="text-[11px] text-accent">
                    {t("optionalToolGuide")}
                  </a>
                )}
              </div>
            </div>
          ))}
        </div>
      </Card>
    </div>
  );
}
