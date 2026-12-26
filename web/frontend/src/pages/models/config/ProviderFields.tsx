import { useId } from "react";
import { useTranslation } from "react-i18next";
import { Input } from "@/components/ui";
import { NetworkModeField } from "@/components/common/NetworkSettings";
import type { ProviderConfig, ProxyMode } from "@/lib/types";
import { ApiTypeSelect, useApiTypes } from "./shared";
import { MediaProtocolField } from "./ModelRoutingFields";

export interface ProviderFieldsValue {
  name: string; base_url: string; api_key: string; api_type: string; proxy_mode: ProxyMode; media_protocol: string;
}
export const EMPTY_PROVIDER_FIELDS: ProviderFieldsValue = {
  name: "", base_url: "", api_key: "", api_type: "openai", proxy_mode: "system", media_protocol: "",
};
export function providerFields(provider: ProviderConfig): ProviderFieldsValue {
  return { name: provider.name, base_url: provider.base_url, api_key: provider.api_key, api_type: provider.api_type,
    proxy_mode: provider.proxy_mode, media_protocol: provider.media_protocol ?? "" };
}

export function ProviderFields({ value, onChange, creating = false, managed = false, clearKey = false }: {
  value: ProviderFieldsValue; onChange: (value: ProviderFieldsValue) => void; creating?: boolean; managed?: boolean; clearKey?: boolean;
}) {
  const { t } = useTranslation("models");
  const prefix = useId();
  const account = useApiTypes().find(item => item.value === value.api_type)?.account;
  const locked = !!account || managed;
  return <div className="grid gap-4 sm:grid-cols-2">
    <div className="space-y-1.5">
      <label htmlFor={`${prefix}-api-type`} className="text-xs font-medium text-muted">{t("providerFields.api_type")}</label>
      <ApiTypeSelect id={`${prefix}-api-type`} value={value.api_type} allowAccounts={creating || managed} disabled={managed}
        onChange={(api_type, info) => {
          const reset = locked || !!info?.account;
          onChange({ ...value, api_type, base_url: (!reset && value.base_url) || info?.default_base_url || "",
            ...(reset ? { api_key: "", media_protocol: "" } : {}) });
        }} />
    </div>
    {(["name", "base_url", "api_key"] as const).filter(key => !locked || key === "name").map((key) => <div key={key} className="space-y-1.5">
      <label htmlFor={`${prefix}-${key}`} className="text-xs font-medium text-muted">{t(`providerFields.${key}`)}</label>
      <Input id={`${prefix}-${key}`} type={key === "api_key" ? "password" : "text"} autoComplete="off"
        disabled={key === "api_key" && clearKey} value={key === "api_key" && clearKey ? "" : value[key]}
        onChange={(event) => onChange({ ...value, [key]: event.target.value })} />
    </div>)}
    <NetworkModeField value={value.proxy_mode} onChange={(proxy_mode) => onChange({ ...value, proxy_mode })} />
    {locked ? <div className="text-xs text-muted sm:col-span-2 rounded-lg bg-secondary p-3 leading-relaxed">
      {t("account.creation", { title: account?.title ?? value.name })} <span className="block mt-1">{value.base_url}</span>
    </div> : <MediaProtocolField value={value.media_protocol} onChange={(protocol) => onChange({ ...value, media_protocol: protocol ?? "" })} />}
  </div>;
}
