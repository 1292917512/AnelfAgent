import type { TFunction } from "i18next";
import i18n from "@/i18n";
import type { ReasoningEffort } from "@/lib/types";

/** reasoning effort 的 7 个等级（与后端 ReasoningEffort 一一对应） */
export const REASONING_EFFORT_VALUES = [
  "off",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const satisfies readonly ReasoningEffort[];

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/**
 * 渲染 7 个 reasoning effort <option>（label 取 t(`${keyPrefix}effort{Off|Minimal|...}`)，
 * 档位名后括号标注下发给端点的具体等级标签，如「深度（high）」）。
 * 各页面命名空间前缀不同：config 页 "tasks."、heartbeat 页 "schedule."、models 页无前缀。
 * 空值/「跟随模型」等首选项由调用方按语义自行添加。
 */
export function ReasoningEffortOptions({ t, keyPrefix = "", levels = REASONING_EFFORT_VALUES, switchOnly }: {
  t: TFunction; keyPrefix?: string; levels?: readonly ReasoningEffort[]; switchOnly?: boolean;
}) {
  const [lp, rp] = i18n.language?.startsWith("zh") ? ["（", "）"] : [" (", ")"];
  return (
    <>
      {levels.map((v) => (
        <option key={v} value={v}>{switchOnly && v !== "off" ? t("effortOn") : `${t(`${keyPrefix}effort${cap(v)}`)}${lp}${v}${rp}`}</option>
      ))}
    </>
  );
}
