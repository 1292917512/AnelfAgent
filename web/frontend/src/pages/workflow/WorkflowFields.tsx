import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { ChevronDown, Plus, Trash2 } from "lucide-react";
import { Button, Input, Select, Textarea } from "@/components/ui";
import type { WorkflowSpec, WorkflowStep } from "@/lib/types";
import { toolArguments } from "./spec-fields";

export function WorkflowFields({ spec, onChange }: { spec: WorkflowSpec; onChange: (spec: WorkflowSpec) => void }) {
  const { t } = useTranslation("workflow");
  const setSteps = (steps: WorkflowStep[]) => onChange({ ...spec, steps });
  const patch = (index: number, changes: Partial<WorkflowStep>) => setSteps(spec.steps.map((step, i) => i === index ? { ...step, ...changes } : step));
  const [active, setActive] = useState(0);
  const referenceKeys = useRef<string[]>([]);
  const changeKey = (index: number, next: string | null) => {
    const previous = referenceKeys.current[index] ?? spec.steps[index]?.key ?? "";
    if (next !== null && (!next.trim() || spec.steps.some((s, i) => i !== index && s.key === next))) {
      referenceKeys.current[index] = previous;
      patch(index, { key: next });
      return;
    }
    if (next === null) {
      referenceKeys.current.splice(index, 1);
      setActive(Math.max(0, Math.min(index, spec.steps.length - 2)));
    } else referenceKeys.current[index] = next;
    setSteps(spec.steps.flatMap((step, i) => {
      if (i === index) return next === null ? [] : [{ ...step, key: next }];
      const updated = { ...step };
      if (previous && step.depends_on?.includes(previous)) {
        updated.depends_on = next === null ? step.depends_on.filter(id => id !== previous) : step.depends_on.map(id => id === previous ? next : id);
      }
      if (previous && step.continue_from === previous) updated.continue_from = next ?? "";
      return [updated];
    }));
  };
  const add = () => {
    const keys = new Set(spec.steps.map(step => step.key));
    let sequence = spec.steps.length + 1;
    while (keys.has("step" + sequence)) sequence++;
    setActive(spec.steps.length);
    setSteps([...spec.steps, { key: "step" + sequence, kind: "ask", goal: "" }]);
  };
  return <div className="space-y-4">
    <label className="block space-y-1 text-sm"><span>{t("builder.name")}</span><Input value={spec.name} onChange={e => onChange({ ...spec, name: e.target.value })} /></label>
    <label className="block space-y-1 text-sm"><span>{t("builder.description")}</span><Textarea rows={2} value={spec.description ?? ""} onChange={e => onChange({ ...spec, description: e.target.value })} /></label>
    {spec.steps.map((step, index) => <fieldset key={index} className="min-w-0 space-y-3 rounded-xl border border-border bg-elevated/40 p-4">
      <legend className="px-1 text-sm font-semibold text-heading"><button type="button" aria-expanded={active === index}
        className="inline-flex min-h-9 items-center gap-2 rounded-md px-1 text-left" onClick={() => setActive(active === index ? -1 : index)}>
        <ChevronDown size={15} className={active === index ? "text-accent" : "-rotate-90 text-muted"} />{t("builder.step", { index: index + 1 })}</button></legend>
      {active !== index ? <button type="button" className="grid w-full gap-1 text-left" onClick={() => setActive(index)}>
        <span className="font-mono text-xs text-muted">{step.key}</span><span className="line-clamp-2 text-sm wrap-anywhere">{step.kind === "tool" ? step.tool : step.goal}</span>
      </button> : <>
      <div className="grid items-end gap-3 sm:grid-cols-2">
        <label className="space-y-1 text-xs">{t("builder.key")}<Input value={step.key} aria-invalid={!step.key.trim() || spec.steps.some((s, i) => i !== index && s.key === step.key)} onChange={e => changeKey(index, e.target.value)} /></label>
        <label className="space-y-1 text-xs">{t("builder.kind")}<Select value={step.kind} onChange={e => {
          const kind = e.target.value === "tool" ? "tool" : "ask";
          const updated: WorkflowStep = { ...step, kind };
          if (kind === "tool") { delete updated.goal; delete updated.context; delete updated.agent_name; delete updated.continue_from; }
          else { delete updated.tool; delete updated.args; delete updated.completion; }
          setSteps(spec.steps.map((s, i) => i === index ? updated : s));
        }}><option value="ask">{t("builder.ask")}</option><option value="tool">{t("builder.tool")}</option></Select></label>
      </div>
      {step.kind === "tool" ? <><label className="block space-y-1 text-sm">{t("builder.toolName")}<Input value={step.tool ?? ""} onChange={e => patch(index, { tool: e.target.value })} /></label>
        <label className="block space-y-1 text-sm">{t("builder.completion")}<Select value={step.completion ?? "result"} onChange={e => patch(index, { completion: e.target.value === "accepted" ? "accepted" : "result" })}>
          <option value="result">{t("builder.waitResult")}</option><option value="accepted">{t("builder.acceptSubmission")}</option>
        </Select></label>
        <label className="block space-y-1 text-sm">{t("builder.args")}<Textarea rows={3} className="font-mono" spellCheck={false}
          value={typeof step.args === "string" ? step.args : JSON.stringify(step.args ?? {}, null, 2)}
          aria-invalid={typeof step.args === "string" && !toolArguments(step.args)} onChange={e => patch(index, { args: e.target.value })} /></label>
        {typeof step.args === "string" && !toolArguments(step.args) && <p role="alert" className="text-sm text-danger">{t("builder.argsInvalid")}</p>}</>
        : <label className="block space-y-1 text-sm">{t("builder.goal")}<Textarea rows={3} value={step.goal ?? ""} onChange={e => patch(index, { goal: e.target.value })} /></label>}
      {(!step.key.trim() || spec.steps.some((s, i) => i !== index && s.key === step.key)) && <p role="alert" className="text-sm text-danger">{t("builder.invalidKey")}</p>}
      {spec.steps.length > 1 && <fieldset className="flex flex-wrap items-center gap-x-4 gap-y-2"><legend className="mb-1 text-xs text-muted">{t("builder.depends")}</legend>
        {spec.steps.map((other, i) => i !== index && other.key && <label key={i} className="flex min-h-8 items-center gap-2 text-sm">
          <input type="checkbox" checked={step.depends_on?.includes(other.key) ?? false} onChange={e => patch(index,
            { depends_on: e.target.checked ? [...(step.depends_on ?? []), other.key] : step.depends_on?.filter(k => k !== other.key) })} />{other.key}</label>)}
      </fieldset>}
      <Button size="sm" variant="ghost" onClick={() => changeKey(index, null)}><Trash2 size={14} />{t("builder.remove")}</Button></>}
    </fieldset>)}
    <Button size="sm" onClick={add}><Plus size={14} />{t("builder.add")}</Button>
  </div>;
}
