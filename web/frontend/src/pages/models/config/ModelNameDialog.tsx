import { useEffect, useId, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import axios from "axios";
import { Copy } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button, Input, Modal } from "@/components/ui";
import { useDialogSession } from "@/hooks/useDialogSession";
import { apiErrorMessage, modelsApi, providersApi } from "@/lib/api";
import type { ModelConfig } from "@/lib/types";

export default function ModelNameDialog({ providerId, source, action, models, onClose, onSaved }: {
  providerId: string;
  source: ModelConfig;
  action: "copy" | "rename";
  models: ModelConfig[];
  onClose: () => void;
  onSaved: (id: string, remote: string) => void;
}) {
  const { t } = useTranslation(["models", "common"]);
  const session = useDialogSession(onClose);
  const formId = useId();
  const nameInput = useRef<HTMLInputElement>(null);
  const copying = action === "copy";
  const [name, setName] = useState(() => {
    if (!copying) return source.id;
    const base = t("copyName", { name: source.id });
    const taken = new Set(models.map(m => m.id));
    let candidate = base;
    for (let n = 2; taken.has(candidate); n++) candidate = `${base}-${n}`;
    return candidate;
  });
  const [remote, setRemote] = useState(source.model);
  const id = name.trim();
  const remoteModel = remote.trim();
  const duplicate = (copying || id !== source.id) && models.some(m => m.id === id);
  const save = useMutation({
    mutationFn: async () => {
      if (copying) return (await providersApi.copyModel(providerId, source.id, id, remoteModel === source.model ? undefined : remoteModel)).data.id;
      if (!(await modelsApi.rename(source.id, id)).data.ok) throw new Error(t("renameUnavailable"));
      return id;
    },
    onSuccess: (savedId) => { onSaved(savedId, remoteModel); session.close(); },
  });
  useEffect(() => {
    const frame = requestAnimationFrame(() => { nameInput.current?.focus(); nameInput.current?.select(); });
    return () => cancelAnimationFrame(frame);
  }, []);

  const conflict = axios.isAxiosError(save.error) && save.error.response?.status === 409;
  const error = duplicate || conflict ? t("copyNameTaken") : save.error && apiErrorMessage(save.error, t("common:requestFailed"));
  const valid = id && !duplicate && !conflict && (copying ? remoteModel || !source.model : id !== source.id);
  return <Modal {...session.surfaceProps} onClose={session.close} dismissible={!save.isPending} title={t(copying ? "copyModel" : "renameModel")}
    width="max-w-md" footer={<>
      <Button onClick={session.close} disabled={save.isPending}>{t("common:cancel")}</Button>
      <Button variant="primary" type="submit" form={formId} disabled={!valid} loading={save.isPending}>
        {copying && <Copy size={14} />}{t(copying ? "createCopy" : "common:save")}
      </Button>
    </>}>
    <form id={formId} className="space-y-4" onSubmit={(event) => {
      event.preventDefault();
      if (valid && !save.isPending) save.mutate();
    }}>
      <p className="break-words text-sm text-muted">{t(copying ? "copyFrom" : "renameHint", { name: source.id })}</p>
      <fieldset disabled={save.isPending} className="space-y-3">
        <label className="block space-y-1"><span className="text-xs font-medium text-muted">{t("configName")}</span>
          <Input ref={nameInput} value={name} required aria-invalid={duplicate || conflict}
            onChange={(event) => { setName(event.target.value); save.reset(); }} />
        </label>
        {copying && <label className="block space-y-1"><span className="text-xs font-medium text-muted">{t("modelName")}</span>
          <Input value={remote} onChange={(event) => setRemote(event.target.value)} />
        </label>}
      </fieldset>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    </form>
  </Modal>;
}
