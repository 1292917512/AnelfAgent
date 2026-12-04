import { useId } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { Select } from "@/components/ui";
import { modelsApi } from "@/lib/api";
import { cn } from "@/lib/utils";

export function ModelTypeField({ value, onChange }: { value: string[]; onChange: (types: string[]) => void }) {
  const { t } = useTranslation("models");
  const query = useQuery({
    queryKey: ["modelTypes"], queryFn: () => modelsApi.modelTypes().then((r) => r.data.types),
    staleTime: Infinity, throwOnError: false,
  });
  const types = [...new Set([...(query.data ?? []), ...value])];
  return <fieldset className="space-y-2">
    <legend className="text-xs font-medium text-muted">{t("modelTypes")}</legend>
    <div className="flex flex-wrap gap-2">
      {types.map((type) => {
        const active = value.includes(type);
        return <button key={type} type="button" aria-pressed={active}
          onClick={() => onChange(active ? value.filter((item) => item !== type) : [...value, type])}
          className={cn("min-h-9 rounded-lg border px-3 text-xs font-medium", active
            ? "border-accent/40 bg-accent-subtle text-accent" : "border-border bg-card text-muted hover:bg-hover")}>
          {t(`modelTypeLabels.${type}`, { defaultValue: type })}
        </button>;
      })}
    </div>
    {query.isError && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
  </fieldset>;
}

export function MediaProtocolField({ value, onChange, inherit = false }: {
  value: string | null; onChange: (protocol: string | null) => void; inherit?: boolean;
}) {
  const id = useId();
  const { t } = useTranslation("models");
  const query = useQuery({
    queryKey: ["mediaProtocols"], queryFn: () => modelsApi.mediaProtocols().then((r) => r.data.protocols),
    staleTime: 30_000, throwOnError: false,
  });
  const protocols = query.data ?? [];
  const selected = protocols.find((p) => p.value === value);
  const capabilities = selected?.capabilities.map((type) => t(`modelTypeLabels.${type}`, { defaultValue: type }));
  return <div className="space-y-1.5">
    <label htmlFor={id} className="text-xs font-medium text-muted">{t("providerFields.media_protocol")}</label>
    <Select id={id} className="w-full" value={value === null ? "inherit" : `protocol:${value}`}
      onChange={(event) => onChange(event.target.value === "inherit" ? null : event.target.value.slice("protocol:".length))}>
      {inherit && <option value="inherit">{t("mediaProtocolInherit")}</option>}
      <option value="protocol:">{t("mediaProtocolAuto")}</option>
      {value && !selected && <option value={`protocol:${value}`}>{value}</option>}
      {protocols.map((p) => <option key={p.value} value={`protocol:${p.value}`}>{p.value}</option>)}
    </Select>
    <p className="text-[11px] leading-4 text-muted">{capabilities?.length
      ? t("mediaProtocolCapabilities", { types: capabilities.join(t("listSeparator")) })
      : t("providerFields.media_protocolHint")}</p>
    {query.isError && <QueryError compact error={query.error} retry={() => void query.refetch()} />}
  </div>;
}
