import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { FileUp, Save, X } from "lucide-react";
import { sshApi } from "./api";
import { Card } from "@/components/common/Card";
import { Textarea } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api";
import { toast } from "@/stores/toast-store";
import type { SshConnection, SshConnectionCreateRequest } from "./types";

const keyModes = ["keep", "none", "path", "paste", "upload"] as const;
type KeyMode = typeof keyModes[number];
const maxKeyBytes = 64 * 1024;

interface ConnectionFormProps {
  /** 编辑目标；null 表示新增 */
  initial: SshConnection | null;
  onDone: () => void;
}

const inputCls =
  "w-full px-3 py-2 text-sm rounded-md border border-border bg-elevated text-foreground " +
  "placeholder:text-muted focus:outline-none focus:ring-1 focus:ring-accent";

export function ConnectionForm({ initial, onDone }: ConnectionFormProps) {
  const { t } = useTranslation("ssh");
  const queryClient = useQueryClient();
  const isEdit = initial !== null;

  const [name, setName] = useState(initial?.name ?? "");
  const [host, setHost] = useState(initial?.host ?? "");
  const [port, setPort] = useState(String(initial?.port ?? 22));
  const [username, setUsername] = useState(initial?.username ?? "");
  const [password, setPassword] = useState("");
  const [keyMode, setKeyMode] = useState<KeyMode>(initial?.has_key ? "keep" : "none");
  const [keyPath, setKeyPath] = useState("");
  const [keyText, setKeyText] = useState("");
  const [keyFile, setKeyFile] = useState<File | null>(null);
  const [passphrase, setPassphrase] = useState("");
  const [description, setDescription] = useState(initial?.description ?? "");

  function changeKeyMode(mode: KeyMode) {
    setKeyMode(mode);
    setKeyPath("");
    setKeyText("");
    setKeyFile(null);
    setPassphrase("");
  }

  const hasCredential = {
    keep: !!initial?.has_key,
    none: !!initial?.has_password || !!password.trim(),
    path: !!keyPath.trim(),
    paste: !!keyText.trim(),
    upload: keyFile !== null,
  }[keyMode];

  async function keyFields(): Promise<Pick<SshConnectionCreateRequest, "key_path" | "private_key" | "passphrase">> {
    if (keyMode === "keep") return { passphrase: passphrase || undefined };
    if (keyMode === "none") return initial?.has_key ? { key_path: "", private_key: "", passphrase: "" } : {};
    if (keyMode === "path") return { key_path: keyPath.trim(), passphrase };

    const source = keyFile ?? new Blob([keyText]);
    if (source.size > maxKeyBytes) throw new Error(t("messages.keyTooLarge"));
    const content = (await source.text()).trim();
    if (!/^-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----/.test(content) || !content.endsWith("PRIVATE KEY-----")) {
      throw new Error(t("messages.invalidKey"));
    }
    return { private_key: content, passphrase };
  }

  const saveMutation = useMutation({
    gcTime: 0,
    mutationFn: async () => {
      const data: SshConnectionCreateRequest = {
        name: name.trim(),
        host: host.trim(),
        port: parseInt(port, 10) || 22,
        username: username.trim(),
        password: password || undefined,
        description: description.trim(),
        ...await keyFields(),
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
          <input id="ssh-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="prod-web" className={inputCls} />
        </div>
        <div>
          <label htmlFor="ssh-host" className="block text-sm font-medium text-heading mb-1.5">{t("fields.host")}</label>
          <input id="ssh-host" value={host} onChange={(e) => setHost(e.target.value)} placeholder="192.168.1.10" className={inputCls} />
        </div>
        <div>
          <label htmlFor="ssh-port" className="block text-sm font-medium text-heading mb-1.5">{t("fields.port")}</label>
          <input id="ssh-port" value={port} onChange={(e) => setPort(e.target.value)} type="number" placeholder="22" className={inputCls} />
        </div>
        <div>
          <label htmlFor="ssh-username" className="block text-sm font-medium text-heading mb-1.5">{t("fields.username")}</label>
          <input id="ssh-username" value={username} onChange={(e) => setUsername(e.target.value)} placeholder="root" className={inputCls} />
        </div>
        <div>
          <label htmlFor="ssh-password" className="block text-sm font-medium text-heading mb-1.5">{t("fields.password")}</label>
          <input
            id="ssh-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            type="password"
            autoComplete="new-password"
            placeholder={initial?.has_password ? t("fields.passwordKeepHint") : t("fields.passwordPlaceholder")}
            className={inputCls}
          />
        </div>
        <div>
          <label htmlFor="ssh-description" className="block text-sm font-medium text-heading mb-1.5">{t("fields.description")}</label>
          <input id="ssh-description" value={description} onChange={(e) => setDescription(e.target.value)} placeholder={t("fields.descriptionPlaceholder")} className={inputCls} />
        </div>
        <fieldset className="min-w-0 md:col-span-2">
          <legend className="text-sm font-medium text-heading mb-2">{t("fields.keySource")}</legend>
          <div className="flex flex-wrap gap-2">
            {keyModes.filter((mode) => mode !== "keep" || initial?.has_key).map((mode) => (
              <label key={mode} className="cursor-pointer">
                <input className="peer sr-only" name="ssh-key-source" type="radio" value={mode}
                  checked={keyMode === mode} onChange={() => changeKeyMode(mode)} />
                <span className="inline-flex min-h-9 items-center rounded-lg border border-border px-3 text-sm text-muted hover:bg-hover peer-focus-visible:ring-2 peer-focus-visible:ring-accent peer-checked:border-accent peer-checked:bg-accent-subtle peer-checked:text-accent">
                  {mode === "none" && initial?.has_key ? t("keyMode.remove") : t(`keyMode.${mode}`)}
                </span>
              </label>
            ))}
          </div>
        </fieldset>
        {keyMode === "path" && (
          <div>
            <label htmlFor="ssh-path" className="block text-sm font-medium text-heading mb-1.5">{t("fields.keyPath")}</label>
            <input id="ssh-path" value={keyPath} onChange={(e) => setKeyPath(e.target.value)} placeholder="~/.ssh/id_rsa" className={inputCls} />
          </div>
        )}
        {keyMode === "paste" && (
          <div className="md:col-span-2">
            <label htmlFor="ssh-key" className="block text-sm font-medium text-heading mb-1.5">{t("fields.keyText")}</label>
            <Textarea id="ssh-key" rows={5} autoComplete="off" spellCheck={false} autoCapitalize="off"
              value={keyText} onChange={(e) => setKeyText(e.target.value)}
              className="font-mono text-xs [&:not(:focus,:placeholder-shown)]:[-webkit-text-security:disc]"
              placeholder={t("fields.keyTextPlaceholder")} />
          </div>
        )}
        {keyMode === "upload" && (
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
        {keyMode !== "none" && (
          <div>
            <label htmlFor="ssh-passphrase" className="block text-sm font-medium text-heading mb-1.5">{t("fields.passphrase")}</label>
            <input id="ssh-passphrase" value={passphrase} onChange={(e) => setPassphrase(e.target.value)}
              type="password" autoComplete="new-password" className={inputCls}
              placeholder={keyMode === "keep" ? t("fields.passwordKeepHint") : t("fields.passphrasePlaceholder")} />
          </div>
        )}
      </fieldset>
      <div className="space-y-1 text-xs leading-relaxed text-muted mt-3">
        {(keyMode === "paste" || keyMode === "upload") && <p>{t("form.importHint")}</p>}
        <p>{t("form.authHint")}</p>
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
