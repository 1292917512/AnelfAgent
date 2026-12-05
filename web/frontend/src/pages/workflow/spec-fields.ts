import type { WorkflowSpec, WorkflowStep } from "@/lib/types";

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** 表单只接收可显示的规格，未展现的高级字段原样传给服务端。 */
export function readWorkflowFields(text: string): WorkflowSpec | null {
  try {
    const value: unknown = JSON.parse(text);
    if (!object(value) || typeof value.name !== "string" || (value.description !== undefined && typeof value.description !== "string") || !Array.isArray(value.steps)) return null;
    const steps: WorkflowStep[] = [];
    for (const step of value.steps) {
      if (!object(step) || typeof step.key !== "string" || (step.kind !== undefined && step.kind !== "ask" && step.kind !== "tool")
        || (step.completion !== undefined && step.completion !== "result" && !(step.kind === "tool" && step.completion === "accepted"))
        || (step.depends_on !== undefined && !(Array.isArray(step.depends_on) && step.depends_on.every(id => typeof id === "string")))
        || (step.args !== undefined && !object(step.args))
        || ["goal", "tool", "continue_from"].some(key => step[key] !== undefined && typeof step[key] !== "string")) return null;
      steps.push({ ...step, key: step.key, kind: step.kind ?? "ask" });
    }
    return { ...value, name: value.name, steps };
  } catch { return null; }
}

export function toolArguments(text: string): Record<string, unknown> | null {
  if (!text.trim()) return {};
  try { const value: unknown = JSON.parse(text); return object(value) ? value : null; }
  catch { return null; }
}

/** 编辑中的工具参数可以暂时是不完整的 JSON，操作前须转为后端的对象类型。 */
export function prepareWorkflow(spec: WorkflowSpec): WorkflowSpec | null {
  const keys = new Set(spec.steps.map(step => step.key));
  if (keys.size !== spec.steps.length || spec.steps.some(step => !step.key.trim())) return null;
  const steps: WorkflowStep[] = [];
  for (const step of spec.steps) {
    if (step.kind === "tool" && typeof step.args === "string") {
      const args = toolArguments(step.args);
      if (!args) return null;
      steps.push({ ...step, args });
    } else steps.push(step);
  }
  return { ...spec, steps };
}
