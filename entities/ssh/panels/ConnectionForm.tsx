import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { FileUp, Save, X } from "lucide-react";
import { sshApi } from "./api";
import { Card } from "@/components/common/Card";
import { Input, Textarea } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api";
import { toast } from "@/stores/toast-store";
import type { SshConnection, SshConnectionCreateRequest } from "./types";

const keySources = ["keep", "path", "paste", "upload"] as const;
type AuthMode = "password" | typeof keySources[number];
const maxKeyBytes = 64 * 1024;

interface ConnectionFormProps {
  /** 编辑目标；null 表示新增 */
  initial: SshConnection | null;
  onDone: () => void;
}

function AuthOptions<T extends string>({ name, legend, value, options, onChange }: {
  name: string;
  legend: string;
  value: T;
  options: readonly T[];
  onChange: (value: T) => void;
}) {
  const { t } = useTranslation("ssh");
  return (
    <fieldset className="min-w-0">
      <legend className="mb-1.5 text-sm font-medium text-heading">{legend}</legend>
      <div className="flex flex-wrap gap-2">
        {options.map((option) => (
          <label key={option} className="cursor-pointer">
            <input className="peer sr-only" name={name} type="radio" value={option}
              checked={value === option} onChange={() => onChange(option)} />
            <span className="inline-flex min-h-9 items-center rounded-lg border border-border px-3 text-sm text-muted hover:bg-hover peer-focus-visible:ring-2 peer-focus-visible:ring-accent peer-checked:border-accent peer-checked:bg-accent-subtle peer-checked:text-accent">
              {t(`auth.${option}`)}
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

export function ConnectionForm({ initial, onDone }: ConnectionFormProps) {
  const { t } = useTranslation("ssh");
  const queryClient = useQueryClient();
  const isEdit = initial !== null;

  const [name, setName] = useState(initial?.name ?? "");
  const [host, setHost] = useState(initial?.host ?? "");
  const [port, setPort] = useState(String(initial?.port ?? 22));
  const [username, setUsername] = useState(initial?.username ?? "");
  const [password, setPassword] = useState("");
  const [mode, setMode] = useState<AuthMode>(initial?.has_key ? "keep" : "password");
  const [keyPath, setKeyPath] = useState("");
  const [keyText, setKeyText] = useState("");
  const [keyFile, setKeyFile] = useState<File | null>(null);
  const [passphrase, setPassphrase] = useState("");
  const [description, setDescription] = useState(initial?.description ?? "");

  function changeMode(next: AuthMode) {
    setMode(next);
    setPassword("");
    setKeyPath("");
    setKeyText("");
    setKeyFile(null);
    setPassphrase("");
  }

  const hasCredential = {
    keep: !!initial?.has_key,
    password: !!initial?.has_password || !!password.trim(),
    path: !!keyPath.trim(),
    paste: !!keyText.trim(),
    upload: keyFile !== null,
  }[mode];

  async function authFields(): Promise<Pick<SshConnectionCreateRequest, "password" | "key_path" | "private_key" | "passphrase">> {
    if (mode === "password") {
      const clearKey = initial?.has_key ? { key_path: "", private_key: "", passphrase: "" } : {};
      return { ...clearKey, password: password || undefined };
    }
    if (mode === "keep") return { passphrase: passphrase || undefined };
    const keyOptions = { passphrase, password: initial?.has_password ? "" : undefined };
    if (mode === "path") return { ...keyOptions, key_path: keyPath.trim() };

    const source = keyFile ?? new Blob([keyText]);
    if (source.size > maxKeyBytes) throw new Error(t("messages.keyTooLarge"));
    const content = (await source.text()).trim();
    if (!/^-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----/.test(content) || !content.endsWith("PRIVATE KEY-----")) {
      throw new Error(t("messages.invalidKey"));
    }
    return { ...keyOptions, private_key: content };
  }

  const saveMutation = useMutation({
    gcTime: 0,
    mutationFn: async () => {
      const data: SshConnectionCreateRequest = {
        name: name.trim(),
        host: host.trim(),
        port: parseInt(port, 10) || 22,
        username: username.trim(),
        description: description.trim(),
        ...await authFields(),
      };
      if (initial) await sshApi.update(initial.name, data);
      else await sshApi.create(data);
    },
    onSuccess: () => {
      toast.success(isEdit ? t("messages.updateSuccess") : t("messages.createSuccess"));
      queryClient.invalidateQueries({ queryKey: ["sshConnections"] });
      onDone();
    },
  });

  return (
    <Card
      title={isEdit ? t("form.editTitle") : t("form.createTitle")}
      actions={
        <button
          onClick={onDone}
          aria-label={t("actions.cancel")}
          disabled={saveMutation.isPending}
          className="p-1.5 rounded-md text-muted hover:text-foreground hover:bg-hover transition-all"
        >
          <X size={16} />
        </button>
      }
    >
      <fieldset disabled={saveMutation.isPending} className="grid min-w-0 grid-cols-1 md:grid-cols-2 gap-4"
        onChange={() => { if (saveMutation.isError) saveMutation.reset(); }}>
        <div>
          <label htmlFor="ssh-name" className="block text-sm font-medium text-heading mb-1.5">{t("fields.name")}</label>
          <Input id="ssh-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="prod-web" />
        </div>
        <div>
          <label htmlFor="ssh-host" className="block text-sm font-medium text-heading mb-1.5">{t("fields.host")}</label>
          <Input id="ssh-host" value={host} onChange={(e) => setHost(e.target.value)} placeholder="192.168.1.10" />
        </div>
        <div>
          <label htmlFor="ssh-port" className="block text-sm font-medium text-heading mb-1.5">{t("fields.port")}</label>
          <Input id="ssh-port" value={port} onChange={(e) => setPort(e.target.value)} type="number" placeholder="22" />
        </div>
        <div>
          <label htmlFor="ssh-username" className="block text-sm font-medium text-heading mb-1.5">{t("fields.username")}</label>
          <Input id="ssh-username" value={username} onChange={(e) => setUsername(e.target.value)} placeholder="root" />
        </div>
        <div className="md:col-span-2">
          <label htmlFor="ssh-description" className="block text-sm font-medium text-heading mb-1.5">{t("fields.description")}</label>
          <Input id="ssh-description" value={description} onChange={(e) => setDescription(e.target.value)} placeholder={t("fields.descriptionPlaceholder")} />
        </div>
        <AuthOptions name="ssh-auth" legend={t("fields.authMethod")} options={["password", "key"] as const}
          value={mode === "password" ? "password" : "key"}
          onChange={(method) => changeMode(method === "password" ? "password" : initial?.has_key ? "keep" : "path")} />
        {mode === "password" ? (
          <div>
            <label htmlFor="ssh-password" className="block text-sm font-medium text-heading mb-1.5">{t("fields.password")}</label>
            <Input id="ssh-password" value={password} onChange={(e) => setPassword(e.target.value)}
              type="password" autoComplete="new-password"
              placeholder={initial?.has_password ? t("fields.passwordKeepHint") : t("fields.passwordPlaceholder")} />
          </div>
        ) : (
          <AuthOptions name="ssh-key-source" legend={t("fields.keySource")} value={mode}
            options={keySources.filter((source) => source !== "keep" || initial?.has_key)} onChange={changeMode} />
        )}
        {mode === "path" && (
          <div>
            <label htmlFor="ssh-path" className="block text-sm font-medium text-heading mb-1.5">{t("fields.keyPath")}</label>
            <Input id="ssh-path" value={keyPath} onChange={(e) => setKeyPath(e.target.value)} placeholder="~/.ssh/id_rsa" />
          </div>
        )}
        {mode === "paste" && (
          <div className="md:col-span-2">
            <label htmlFor="ssh-key" className="block text-sm font-medium text-heading mb-1.5">{t("fields.keyText")}</label>
            <Textarea id="ssh-key" rows={5} autoComplete="off" spellCheck={false} autoCapitalize="off"
              value={keyText} onChange={(e) => setKeyText(e.target.value)}
              className="font-mono text-xs [&:not(:focus,:placeholder-shown)]:[-webkit-text-security:disc]"
              placeholder={t("fields.keyTextPlaceholder")} />
          </div>
        )}
        {mode === "upload" && (
          <div className="min-w-0">
            <label htmlFor="ssh-key-file" className="block text-sm font-medium text-heading mb-1.5">{t("fields.keyFile")}</label>
            <input id="ssh-key-file" type="file" className="peer sr-only"
              onChange={(e) => setKeyFile(e.target.files?.[0] ?? null)} />
            <label htmlFor="ssh-key-file" className="flex min-h-10 items-center gap-2 rounded-lg border border-dashed border-border-strong px-3 text-sm cursor-pointer hover:bg-hover peer-focus-visible:ring-2 peer-focus-visible:ring-accent">
              <FileUp size={16} className="shrink-0 text-accent" />
              <span className="truncate">{keyFile?.name ?? t("actions.chooseFile")}</span>
            </label>
          </div>
        )}
        {mode !== "password" && (
          <div>
            <label htmlFor="ssh-passphrase" className="block text-sm font-medium text-heading mb-1.5">{t("fields.passphrase")}</label>
            <Input id="ssh-passphrase" value={passphrase} onChange={(e) => setPassphrase(e.target.value)}
              type="password" autoComplete="new-password"
              placeholder={mode === "keep" ? t("fields.passwordKeepHint") : t("fields.passphrasePlaceholder")} />
          </div>
        )}
      </fieldset>
      <div className="space-y-1 text-xs leading-relaxed text-muted mt-3">
        {mode === "password" && initial?.has_key && <p>{t("form.removeKeyHint")}</p>}
        {mode !== "password" && mode !== "keep" && initial?.has_password && <p>{t("form.removePasswordHint")}</p>}
        {(mode === "paste" || mode === "upload") && <p>{t("form.importHint")}</p>}
        {initial?.status === "connected" && <p>{t("form.reconnectHint")}</p>}
      </div>
      {saveMutation.isError && (
        <p role="alert" className="mt-3 text-sm text-danger">
          {apiErrorMessage(saveMutation.error, t("messages.saveFailed"))}
        </p>
      )}
      <div className="flex justify-end gap-2 mt-4">
        <button
          onClick={onDone}
          disabled={saveMutation.isPending}
          className="px-4 py-2 text-sm rounded-md border border-border bg-elevated text-muted hover:bg-hover transition-all"
        >
          {t("actions.cancel")}
        </button>
        <button
          onClick={() => saveMutation.mutate()}
          disabled={saveMutation.isPending || !name.trim() || !host.trim() || !username.trim() || !hasCredential}
          className="flex items-center gap-1.5 px-4 py-2 text-sm rounded-md bg-accent text-white hover:opacity-90 disabled:opacity-50 transition-all"
        >
          <Save size={15} /> {t("actions.save")}
        </button>
      </div>
    </Card>
  );
}
