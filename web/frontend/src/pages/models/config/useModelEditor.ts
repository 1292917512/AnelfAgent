import { useRef, useState } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { modelsApi } from "@/lib/api";
import { isApiConflict } from "@/lib/api/client";
import { useGenerateThinking, useRefreshModels } from "@/lib/model-queries";
import type { ModelConfig, ProviderConfig, TestChatResult, UpdateModelConfig } from "@/lib/types";
import { formatBuiltinTools, parseBuiltinTools, parseHeaders, parseJsonObject, validateModelFields, type ModelFieldErrors } from "./model-editor-data";
import { remoteModelsQuery } from "./remote-models-query";

type JsonField = "request_params" | "extra_body" | "extra_headers";
export interface ModelTestState { status: "idle" | "running" | "success" | "error"; result?: TestChatResult; snapshot?: string }

export function useModelEditor(provider: ProviderConfig, model: ModelConfig, onSaved: () => void) {
  const { t } = useTranslation("models");
  const client = useQueryClient();
  const refresh = useRefreshModels();
  const [revision, setRevision] = useState(model.config_revision);
  const [draft, setDraft] = useState<UpdateModelConfig>(() => ({
    model: model.model,
    context_window: model.context_window ?? 0,
    max_tokens: model.max_tokens ?? null,
    temperature: model.temperature ?? null,
    temperature_mode: model.temperature_mode ?? "auto",
    top_p: model.top_p ?? null,
    chat_protocol: model.chat_protocol ?? "chat_completions",
    cache_system_prompt: model.cache_system_prompt ?? false,
    supports_vision: model.supports_vision,
    supports_video: model.supports_video,
    vision_format: model.vision_format,
    supports_tools: model.supports_tools,
    supports_forced_tool_choice: model.supports_forced_tool_choice,
    supports_reasoning: model.supports_reasoning,
    reasoning_effort: model.reasoning_effort ?? "",
    reply_reasoning_auto: model.reply_reasoning_auto ?? false,
    reply_reasoning_auto_rounds: model.reply_reasoning_auto_rounds,
    model_types: model.model_types,
    media_protocol_override: model.media_protocol_override ?? null,
    enabled: model.enabled,
  }));
  const [fieldErrors, setFieldErrors] = useState<ModelFieldErrors>({});
  const patch = (p: Partial<UpdateModelConfig>) => {
    setDraft((d) => ({ ...d, ...p }));
    setFieldErrors({});
  };

  const [jsonDrafts, setJsonDrafts] = useState<Record<JsonField, string>>(() => ({
    request_params: JSON.stringify(model.request_params ?? {}, null, 2),
    extra_body: JSON.stringify(model.extra_body ?? {}, null, 2),
    extra_headers: JSON.stringify(model.extra_headers ?? {}, null, 2),
  }));
  const [jsonEnabled, setJsonEnabled] = useState<Record<JsonField, boolean>>(() => ({
    request_params: Object.keys(model.request_params ?? {}).length > 0,
    extra_body: Object.keys(model.extra_body ?? {}).length > 0,
    extra_headers: Object.keys(model.extra_headers ?? {}).length > 0,
  }));
  // 协约可能被工作区或供应商批量生成。只有手动编辑才提交它，避免旧表单覆盖新协约。
  const savedThinking = JSON.stringify(model.thinking ?? {}, null, 2);
  const [thinkingDraft, setThinkingDraft] = useState<string | null>(null);
  const [jsonErrors, setJsonErrors] = useState<Partial<Record<JsonField | "thinking", string>>>({});
  const editThinking = (text: string) => {
    setThinkingDraft(text === savedThinking ? null : text);
    setJsonErrors((prev) => ({ ...prev, thinking: undefined }));
  };
  const [builtinToolsText, setBuiltinToolsText] = useState(() => formatBuiltinTools(model.builtin_tools ?? []));
  const [builtinToolsError, setBuiltinToolsError] = useState<string>();
  const snapshot = JSON.stringify({ draft, jsonDrafts, jsonEnabled, builtinToolsText });
  const [savedSnapshot, setSavedSnapshot] = useState(snapshot);
  const [test, setTest] = useState<ModelTestState>({ status: "idle" });
  const saving = useRef(false);
  const remoteQuery = useQuery({ ...remoteModelsQuery(provider.id), enabled: false });
  const update = useMutation({
    mutationFn: (payload: UpdateModelConfig) => modelsApi.update(model.id, payload, revision),
    onSuccess: ({ data }) => {
      setRevision(data.config_revision);
      return Promise.all([refresh(), client.invalidateQueries({ queryKey: ["providers"] })]);
    },
    onError: error => { if (isApiConflict(error)) void refresh(); },
  });
  const generation = useGenerateThinking(model.id, (result) => {
    setRevision(result.config_revision);
    const nextDraft = { ...draft, reply_reasoning_auto: result.reply_reasoning_auto };
    setDraft(nextDraft);
    setSavedSnapshot(JSON.stringify({ draft: nextDraft, jsonDrafts, jsonEnabled, builtinToolsText }));
    setTest({ status: "idle" });
  });
  const batchActive = useIsMutating({ mutationKey: ["providerThinking", provider.id] }) > 0;
  const busy = update.isPending || generation.isPending || test.status === "running";
  const conflict = isApiConflict(update.error) || (!busy && !!revision && revision !== model.config_revision);
  const buildPayload = (): UpdateModelConfig | null => {
    const errors: typeof jsonErrors = {};
    const invalidFields = validateModelFields(draft);
    if (model.temperature_capability?.exclusive_max && draft.temperature === 2 && model.temperature !== 2)
      invalidFields.temperature = "sampling.exclusive";
    setFieldErrors(invalidFields);
    const payload: UpdateModelConfig = { ...draft, model: draft.model?.trim() };
    for (const field of ["request_params", "extra_body", "extra_headers", "thinking"] as const) {
      try {
        if (field === "thinking" && thinkingDraft === null) continue;
        const text = field === "thinking" ? thinkingDraft?.trim() || "{}" : jsonEnabled[field] ? jsonDrafts[field] : "{}";
        if (field === "extra_headers") payload.extra_headers = parseHeaders(text);
        else payload[field] = parseJsonObject(text);
      } catch (error) {
        errors[field] = t(error instanceof SyntaxError ? "invalidJson" : error instanceof Error ? error.message : "invalidJson");
      }
    }
    setJsonErrors(errors);
    let builtinError: string | undefined;
    try { payload.builtin_tools = parseBuiltinTools(builtinToolsText); }
    catch (error) { builtinError = t(error instanceof SyntaxError ? "invalidJson" : error instanceof Error ? error.message : "invalidJson"); }
    setBuiltinToolsError(builtinError);
    return Object.keys(errors).length || Object.keys(invalidFields).length || builtinError ? null : payload;
  };
  const save = async (withTest: boolean) => {
    if (saving.current || busy || conflict) return;
    const payload = buildPayload();
    if (!payload) return;
    saving.current = true;
    const submitted = snapshot;
    try {
      try { await update.mutateAsync(payload); }
      catch { return; }
      setThinkingDraft(null);
      setSavedSnapshot(submitted);
      if (!withTest) { onSaved(); return; }
      setTest({ status: "running", snapshot: submitted });
      try {
        const { data } = await modelsApi.testChat(provider.id, model.id);
        setTest({ status: data.ok ? "success" : "error", result: data, snapshot: submitted });
      } catch (error) {
        setTest({ status: "error", snapshot: submitted, result: { ok: false, error: error instanceof Error ? error.message : String(error) } });
      }
    } finally {
      saving.current = false;
    }
  };
  return { draft, patch, fieldErrors, jsonDrafts, setJsonDrafts, jsonEnabled, setJsonEnabled, jsonErrors, setJsonErrors,
    savedBuiltinTools: model.builtin_tools ?? [], builtinToolsText, setBuiltinToolsText, builtinToolsError, setBuiltinToolsError, remoteQuery,
    remoteIds: (remoteQuery.data?.models ?? []).map((item) => item.id), test, busy, save, error: update.error,
    conflict, generation, batchActive, thinking: thinkingDraft ?? savedThinking, editThinking,
    dirty: thinkingDraft !== null || snapshot !== savedSnapshot,
    stale: test.snapshot !== undefined && (thinkingDraft !== null || test.snapshot !== snapshot) };
}
export type ModelEditorState = ReturnType<typeof useModelEditor>;
