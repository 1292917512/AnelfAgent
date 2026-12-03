import { lazy, Suspense } from "react";
import { useTranslation } from "react-i18next";
import { MemorySourceLink } from "@/components/common/MemorySourceLink";
import { Select } from "@/components/ui/Select";
import { memoryReferenceHref } from "@/lib/memory-navigation";
import type { GoalStep } from "@/lib/types";
import { cn } from "@/lib/utils";

const ReactMarkdown = lazy(() => import("react-markdown"));

const statuses = [
  ["pending", "stepPending"], ["in_progress", "stepInProgress"],
  ["completed", "stepCompleted"], ["skipped", "stepSkipped"],
] as const;

/** 只将步骤正文中的原生引用变为查阅入口，代码示例和普通备注保留为文本。 */
function StepText({ text }: { text: string }) {
  if (!text.includes("](anelf-ref:") && !text.includes("](mem:") && !text.includes("](./")) return <>{text}</>;
  return <Suspense fallback={text}><ReactMarkdown allowedElements={["p", "a", "code", "pre"]} unwrapDisallowed
    urlTransform={url => memoryReferenceHref(url) ?? ""}
    components={{ a: ({ href, node, children }) => {
      const pos = node?.position;
      return href ? <MemorySourceLink to={href}>{children}</MemorySourceLink>
        : pos ? text.slice(pos.start.offset, pos.end.offset) : children;
    } }}>{text}</ReactMarkdown></Suspense>;
}

export function GoalSteps({ steps, readOnly, onChange }: {
  steps: GoalStep[];
  readOnly: boolean;
  onChange: (index: number, status: GoalStep["status"]) => void;
}) {
  const { t } = useTranslation("memory");
  if (!steps.length) return <p className="text-sm text-muted">{t("noSteps")}</p>;
  return <div className="space-y-1.5">
    <span className="text-xs font-medium text-heading">{t("stepsLabel")} ({steps.filter(s => s.status === "completed").length}/{steps.length})</span>
    <ul className="space-y-1.5">{steps.map((step, index) => {
      const title = step.content || step.step || "";
      return <li key={step.step_id ?? index} className="flex flex-wrap items-start gap-2 rounded-md border border-border bg-elevated p-2">
        <div className="min-w-0 flex-1 basis-40 whitespace-pre-wrap break-words">
          <div className={cn("text-sm", step.status === "completed" || step.status === "skipped" ? "text-muted line-through" : "text-foreground")}><StepText text={title} /></div>
          {step.note && <div className="mt-1 text-xs text-muted"><StepText text={step.note} /></div>}
        </div>
        <Select value={step.status} disabled={readOnly} aria-label={t("stepStatusFor", { step: title })}
          onChange={e => {
            const next = statuses.find(([status]) => status === e.target.value);
            if (next && next[0] !== step.status) onChange(index, next[0]);
          }}>
          {statuses.map(([status, label]) => <option key={status} value={status}>{t(label)}</option>)}
        </Select>
      </li>;
    })}</ul>
  </div>;
}
