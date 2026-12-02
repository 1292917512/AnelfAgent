import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { QueryError } from "@/components/common/AsyncState";
import { Button, Input, Select, Textarea } from "@/components/ui";
import { judgmentApi } from "@/lib/api";
import type { DecisionModel, JudgmentAnswer, JudgmentEvaluation } from "@/lib/types";

function readPicture(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => typeof reader.result === "string" ? resolve(reader.result) : reject(new Error(file.name));
    reader.onerror = () => reject(reader.error ?? new Error(file.name));
    reader.readAsDataURL(file);
  });
}

export function JudgmentTrial({ id, model }: { id: string; model: DecisionModel }) {
  const { t } = useTranslation("models");
  const [type, setType] = useState<JudgmentAnswer["type"]>("noul");
  const [prompt, setPrompt] = useState("");
  const [state, setState] = useState("");
  const [levels, setLevels] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const types: JudgmentAnswer["type"][] = ["noul", "choice", "score"];
  if (model.supports_box) types.push("box");
  const items = levels.split("\n").map((line) => line.trim()).filter(Boolean);
  const needsItems = type === "score" || type === "choice";
  const valid = prompt.trim() && (state.trim() || files.length) && (!needsItems || items.length)
    && (type !== "choice" || new Set(items).size === items.length) && (type !== "box" || files.length);
  const trial = useMutation({
    mutationFn: async () => {
      const question: JudgmentEvaluation["questions"][string] = { type, instructions: prompt.trim() };
      if (type === "score") question.criteria = items;
      if (type === "choice") question.criteria = Object.fromEntries(items.map((item) => [item, item]));
      const images = await Promise.all(files.map(readPicture));
      const { data } = await judgmentApi.evaluate({ model_id: id, state, questions: { result: question }, images });
      return { data, preview: images.length === 1 ? images[0] : null };
    },
  });
  const answer = trial.data?.data.answers.result;
  const box = answer?.type === "box" ? answer.box : null;

  return <details className="mt-3 rounded-md border border-border p-3 text-sm">
    <summary className="cursor-pointer font-medium text-heading">{t("judgment.trial")}</summary>
    <fieldset disabled={trial.isPending} onChange={() => trial.reset()} className="mt-3 space-y-3">
      <label className="block space-y-1">{t("judgment.questionType")}<Select value={type} aria-label={t("judgment.questionType")} className="w-full" onChange={(e) => {
        const next = types.find((item) => item === e.target.value);
        if (next) setType(next);
      }}>{types.map((item) => <option key={item} value={item}>{t(`judgment.questionTypes.${item}`)}</option>)}</Select></label>
      <label className="block space-y-1">{t("judgment.question")}<Input value={prompt} onChange={(e) => setPrompt(e.target.value)} /></label>
      {needsItems && <label className="block space-y-1">{t("judgment.criteriaLines")}<Textarea value={levels} onChange={(e) => setLevels(e.target.value)} /></label>}
      <label className="block space-y-1">{t("judgment.inputState")}<Textarea value={state} onChange={(e) => setState(e.target.value)} /></label>
      {model.supports_vision && <label className="block space-y-1">{t("judgment.uploadImages")}<Input type="file" multiple accept="image/*"
        onChange={(e) => setFiles(Array.from(e.target.files ?? []))} /></label>}
      {files.length > 1 && <ol className="list-inside list-decimal text-xs text-muted">{files.map((file, i) => <li key={i}>{file.name}</li>)}</ol>}
      <Button size="sm" variant="primary" loading={trial.isPending} disabled={!valid} onClick={() => trial.mutate()}>{t("judgment.runTrial")}</Button>
    </fieldset>
    {trial.error && <QueryError compact error={trial.error} />}
    {trial.data && <div aria-live="polite" className="mt-3 space-y-2">
      {box && trial.data.preview && <div className="relative inline-block max-w-full">
        <img src={trial.data.preview} alt={t("judgment.boxPreview")} className="block max-h-72 max-w-full" />
        <div className="pointer-events-none absolute border-2 border-accent" style={{ left: `${100 * box.left}%`, top: `${100 * box.top}%`,
          width: `${100 * (box.right - box.left)}%`, height: `${100 * (box.bottom - box.top)}%` }} />
      </div>}
      {answer && <pre className="overflow-x-auto whitespace-pre-wrap rounded-md bg-bg p-2 text-xs">{JSON.stringify(answer, null, 2)}</pre>}
      {!!trial.data.data.missing.length && <p className="text-warn">{t("judgment.missing", { ids: trial.data.data.missing.join(", ") })}</p>}
    </div>}
  </details>;
}
