import { useState, type ReactNode } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui";
import { modelsApi } from "@/lib/api";
import { apiErrorMessage, isApiConflict } from "@/lib/api/client";
import { useRefreshModels } from "@/lib/model-queries";
import type { ModelPriorityItem, UpdateModelConfig } from "@/lib/types";

/** 只提交编辑过的字段。用户第一次改动时记录版本，其他设备的更新不能悄悄覆盖草稿。 */
export function ModelDefaultsForm<T extends UpdateModelConfig>({ model, hint, failure, valid, children }: {
  model: ModelPriorityItem; hint: string; failure: string;
  valid?: (draft: Partial<T>) => boolean;
  children: (draft: Partial<T>, patch: (change: Partial<T>) => void) => ReactNode;
}) {
  const { t } = useTranslation("models");
  const refresh = useRefreshModels();
  const [draft, setDraft] = useState<Partial<T>>({});
  const [version, setVersion] = useState<string>();
  const dirty = Object.keys(draft).length > 0;
  const save = useMutation({
    mutationFn: () => modelsApi.update(model.id, draft, version),
    retry: false,
    onSuccess: async () => { await refresh(); setDraft({}); setVersion(undefined); },
    onError: error => { if (isApiConflict(error)) void refresh(); },
  });
  const conflict = isApiConflict(save.error) || (dirty && !!version && version !== model.config_revision && !save.isPending);
  function patch(change: Partial<T>) {
    if (!dirty) setVersion(model.config_revision);
    if (!conflict) save.reset();
    setDraft(previous => ({ ...previous, ...change }));
  }
  return <fieldset disabled={save.isPending} className="min-w-0 space-y-3">
    <p className="text-xs leading-relaxed text-muted">{hint}</p>
    {children(draft, patch)}
    {conflict ? <p role="alert" className="text-xs text-warn">{t("modelEditConflict")}</p> :
      save.error && <p role="alert" className="text-xs text-danger">{apiErrorMessage(save.error, failure)}</p>}
    <Button size="sm" className="w-full" variant="primary" loading={save.isPending}
      disabled={!dirty || conflict || valid?.(draft) === false} onClick={() => save.mutate()}>
      {t(save.isSuccess ? "defaultsSaved" : "saveDefaults")}
    </Button>
  </fieldset>;
}
