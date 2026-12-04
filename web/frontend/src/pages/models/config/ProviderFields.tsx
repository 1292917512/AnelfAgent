import { useId } from "react";
import { useTranslation } from "react-i18next";
import { Input } from "@/components/ui";
import { NetworkModeField } from "@/components/common/NetworkSettings";
import type { ProviderConfig, ProxyMode } from "@/lib/types";
import { ApiTypeSelect } from "./shared";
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

export function ProviderFields({ value, onChange }: { value: ProviderFieldsValue; onChange: (value: ProviderFieldsValue) => void }) {
  const { t } = useTranslation("models");
  const prefix = useId();
  return <div className="grid gap-4 sm:grid-cols-2">
    {(["name", "base_url", "api_key"] as const).map((key) => <div key={key} className="space-y-1.5">
      <label htmlFor={`${prefix}-${key}`} className="text-xs font-medium text-muted">{t(`providerFields.${key}`)}</label>
      <Input id={`${prefix}-${key}`} type={key === "api_key" ? "password" : "text"} value={value[key]} autoComplete="off"
        onChange={(event) => onChange({ ...value, [key]: event.target.value })} />
    </div>)}
    <div className="space-y-1.5">
      <label htmlFor={`${prefix}-api-type`} className="text-xs font-medium text-muted">{t("providerFields.api_type")}</label>
      <ApiTypeSelect id={`${prefix}-api-type`} value={value.api_type} onChange={(api_type, info) =>
        onChange({ ...value, api_type, base_url: value.base_url || info?.default_base_url || "" })} />
    </div>
    <NetworkModeField value={value.proxy_mode} onChange={(proxy_mode) => onChange({ ...value, proxy_mode })} />
    <MediaProtocolField value={value.media_protocol} onChange={(protocol) => onChange({ ...value, media_protocol: protocol ?? "" })} />
  </div>;
}
