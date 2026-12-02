/** 判断服务商与模型目录、状态和诊断；运行策略沿用统一配置元数据。 */

import { api } from "./client";
import type { DecisionProvider, JudgmentCatalog, JudgmentEvaluation, JudgmentProbe, JudgmentReport, JudgmentStatus, JudgmentTestResult } from "@/lib/types";

// 连通检查和推理均由服务端配置限时，错误在当前面板展示。
const diagnosticRequest = { timeout: 0, errorFeedback: "local" } as const;

export const judgmentApi = {
  evaluate: (body: JudgmentEvaluation) => api.post<JudgmentReport>("/judgment/evaluate", body, diagnosticRequest),
  status: () => api.get<JudgmentStatus>("/judgment/status"),
  test: (model_id = "", inference = false, sample: JudgmentProbe = "text") =>
    api.post<JudgmentTestResult>("/judgment/test", {
      model_id, inference, case: inference && sample !== "text" ? sample : undefined,
    }, diagnosticRequest),
  catalog: () => api.get<JudgmentCatalog>("/judgment/providers"),
  saveProvider: (id: string, provider: DecisionProvider) => api.put<JudgmentCatalog>(`/judgment/providers/${encodeURIComponent(id)}`, provider),
  deleteProvider: (id: string) => api.delete<JudgmentCatalog>(`/judgment/providers/${encodeURIComponent(id)}`),
  setDefault: (model_id: string) => api.put<JudgmentCatalog>("/judgment/default", { model_id }),
  setPriority: (model_ids: string[]) => api.put<JudgmentCatalog>("/judgment/priority", { model_ids }),
};
