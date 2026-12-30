/** Web 消息按会话归集，实时过程、计划与文件事件分发给各自的状态容器。 */
import type {
  ChatBucket,
  ChatMessage,
  ChatSseEventMap,
  ContextUsage,
  DelegationNode,
  PlanRecord,
  SseContextUsageEvent,
  SseDelegationProgressEvent,
  SseDelegationResolvedEvent,
  SseDelegationStartedEvent,
  SseEventBase,
  SseFileDiffEvent,
  SseMediaEvent,
  SsePlanCancelledEvent,
  SsePlanDeletedEvent,
  SsePlanStatusChangedEvent,
  SsePlanStepUpdatedEvent,
  SsePlanSubmittedEvent,
  SseReplyEvent,
  SseExtensionEvent,
  SseTurnEndEvent,
  UiCommandPayload,
} from "@/lib/types";
import type { ActivityDelta, ActivityRun, ActivitySnapshot } from "@/lib/types/activity";
import { ActivityStreamDecoder } from "@/lib/activity-stream";
import { useActivityStore } from "./activity-store";
import { useDelegationStore } from "./delegation-store";
import { usePlanStore } from "./plan-store";
import { useWorkbenchStore } from "./workbench-store";
import { useChangesStore } from "./changes-store";
import { touchSendWatchdog, nextCid, DEFAULT_CHAT_ID } from "./chat-shared";

export interface ChatSseContext {
  updateBucket: (chatId: string, fn: (b: ChatBucket) => Partial<ChatBucket>) => void;
  getActiveChatId: () => string;
  setContextUsage: (usage: ContextUsage, chatId: string) => void;
  onTurnEnd?: (chatId: string, messageId?: string) => void;
  onActivityEnd?: (chatId: string) => void;
  onSubmissionFailed?: (chatId: string, cid: string) => void;
  onRuntimeIdle?: () => void;
  onModelsChanged?: () => void;
}

export function routeChatId(data: SseEventBase): string {
  return typeof data.chat_id === "string" && data.chat_id ? data.chat_id : DEFAULT_CHAT_ID;
}

function dispatchUiCommand(data: UiCommandPayload) {
  const wb = useWorkbenchStore.getState();
  switch (data.command) {
    case "notify":
      wb.pushNotification({
        id: data.id || nextCid(),
        title: data.title || "",
        content: data.content || "",
        level: (data.level as "info" | "success" | "warning" | "error") || "info",
        ts: data.ts || Date.now() / 1000,
      });
      break;
    case "ask":
      if (data.ask_id && data.question) {
        wb.pushAsk({
          ask_id: data.ask_id,
          question: data.question,
          options: data.options || [],
          ts: data.ts || Date.now() / 1000,
          expires_at: data.expires_at,
        });
      }
      break;
    case "ask_closed":
      if (data.ask_id) wb.resolveAsk(data.ask_id);
      break;
    case "open_panel":
      if (data.panel) wb.openPanel(data.panel, data.payload || "");
      break;
    case "compose":
      if (data.text) wb.setDraft(data.text);
      break;
  }
}

/** 往 EventSource 上挂载全部 chat SSE 事件监听 */
export function attachChatSseHandlers(es: EventSource, ctx: ChatSseContext, isCurrent: () => boolean, recover: () => void, received: () => void = () => {}): () => void {
  const { updateBucket } = ctx;
  const activity = new ActivityStreamDecoder();
  let activityEpoch = "";
  let activityFrame: number | null = null;
  let activityTimer: ReturnType<typeof setTimeout> | undefined;
  const pendingActivity = new Map<string, ActivityRun>();
  const settleCompleted = (runs: ActivityRun[]) => {
    const chats = new Set(runs.filter((run) => run.status !== "running" && run.kind === "conversation"
      && run.source?.channel === "webui").map((run) => run.source.session || DEFAULT_CHAT_ID));
    for (const id of chats) ctx.onActivityEnd?.(id);
  };
  const flushActivity = () => {
    if (activityFrame != null) cancelAnimationFrame(activityFrame);
    clearTimeout(activityTimer); activityTimer = undefined;
    activityFrame = null;
    if (isCurrent() && pendingActivity.size) {
      const runs = [...pendingActivity.values()];
      useActivityStore.getState().receiveMany(activityEpoch, runs);
      if (runs.some((run) => run.status !== "running")) settleCompleted(runs);
    }
    pendingActivity.clear();
  };
  const deliverActivity = (epoch: string, run: ActivityRun) => {
    if (activityEpoch !== epoch) pendingActivity.clear();
    activityEpoch = epoch;
    pendingActivity.delete(run.id);
    pendingActivity.set(run.id, run);
    while (pendingActivity.size > 20) pendingActivity.delete(pendingActivity.keys().next().value!);
    if (run.status !== "running" || run.control === "stopping" || run.control === "resuming") flushActivity();
    else if (document.hidden) activityTimer ??= setTimeout(flushActivity, 250);
    else if (activityFrame == null) activityFrame = requestAnimationFrame(flushActivity);
  };
  const listen = (name: string, handler: (event: MessageEvent<string>) => void) => {
    es.addEventListener(name, (event: MessageEvent<string>) => { if (isCurrent()) { received(); handler(event); } });
  };

  listen("runtime_idle", () => ctx.onRuntimeIdle?.());
  listen("models_changed", () => ctx.onModelsChanged?.());

  listen("message_failed", (event) => {
    try {
      const data = JSON.parse(event.data) as { chat_id?: string; message_id: string };
      if (data.message_id) ctx.onSubmissionFailed?.(routeChatId(data), data.message_id);
    } catch { /* Ignore invalid event data. */ }
  });


  const receiveText = (role: "user" | "assistant") => (event: MessageEvent<string>) => {
    try {
      const data = JSON.parse(event.data) as SseReplyEvent;
      if (typeof data.content !== "string") return;
      const chatId = routeChatId(data);
      const cid = typeof data.cid === "string" && data.cid ? data.cid : undefined;
      const incoming = role === "assistant" && chatId !== ctx.getActiveChatId();
      updateBucket(chatId, (bucket) => {
        if (cid && bucket.messages.some((message) => message.role === role && message.cid === cid)) return {};
        const message: ChatMessage = {
          role, content: data.content, ts: Date.now() / 1000, ...(cid ? { cid } : { localKey: nextCid() }),
        };
        if (role === "user") message.voice = "transcript";
        return { messages: [...bucket.messages, message], unread: bucket.unread + Number(incoming) };
      });
    } catch { /* Ignore invalid event data. */ }
  };
  listen("voice_transcript", receiveText("user"));
  listen("reply", receiveText("assistant"));

  listen("voice_spoken", (event) => {
    try {
      const data = JSON.parse(event.data) as ChatSseEventMap["voice_spoken"];
      if (typeof data.cid !== "string" || !data.cid) return;
      updateBucket(routeChatId(data), (bucket) => {
        const index = bucket.messages.findIndex((message) => message.role === "assistant" && message.cid === data.cid);
        const target = bucket.messages[index];
        if (!target || target.voice === "spoken") return {};
        const messages = [...bucket.messages];
        messages[index] = { ...target, voice: "spoken" };
        return { messages };
      });
    } catch { /* Ignore invalid event data. */ }
  });

  listen("turn_end", (e) => {
    try {
      const data = (e.data ? JSON.parse(e.data) : {}) as SseTurnEndEvent;
      const chatId = routeChatId(data);
      ctx.onTurnEnd?.(chatId, data.message_id);
    } catch { /* Ignore invalid event data. */ }
  });

  listen("media", (e) => {
    try {
      const data = JSON.parse(e.data) as SseMediaEvent;
      const chatId = routeChatId(data);
      const isBackground = chatId !== ctx.getActiveChatId();
      updateBucket(chatId, (b) => {
        if (data.cid && b.messages.some((message) => message.role === "assistant" && message.cid === data.cid)) return {};
        const msg: ChatMessage = {
          role: "assistant",
          content: data.caption || "",
          cid: data.cid || nextCid(),
          ts: Date.now() / 1000,
          media_type: data.media_type,
          url: data.url,
          caption: data.caption,
        };
        return {
          messages: [...b.messages, msg],
          unread: isBackground ? b.unread + 1 : b.unread,
        };
      });
    } catch { /* ignore */ }
  });

  listen("extension", (e) => {
    try {
      const data = JSON.parse(e.data) as SseExtensionEvent;
      if (typeof data.chat_id !== "string" || !data.chat_id || typeof data.extension?.type !== "string" || typeof data.extension.fallback !== "string" || !data.extension.payload || typeof data.extension.payload !== "object" || Array.isArray(data.extension.payload)) return;
      const chatId = routeChatId(data);
      const isBackground = chatId !== ctx.getActiveChatId();
      updateBucket(chatId, (b) => {
        const msg: ChatMessage = {
          role: "assistant",
          content: "",
          cid: nextCid(),
          ts: Date.now() / 1000,
          extension: data.extension,
        };
        return {
          messages: [
            ...b.messages,
            msg,
          ],
          unread: isBackground ? b.unread + 1 : b.unread,
        };
      });
    } catch { /* ignore */ }
  });

  listen("ui_command", (e) => {
    try {
      dispatchUiCommand(JSON.parse(e.data) as UiCommandPayload);
    } catch { /* ignore */ }
  });

  const receiveActivity = (event: MessageEvent<string>) => {
    try {
      const data = JSON.parse(event.data) as { epoch: string; run: ActivityRun };
      if (!data.epoch || !data.run?.id || !Array.isArray(data.run.entries)) return;
      deliverActivity(data.epoch, activity.receive(data.epoch, data.run));
      const source = data.run.source;
      if (source?.channel === "webui" && source.kind === "user") touchSendWatchdog(source.session || DEFAULT_CHAT_ID);
    } catch { /* Ignore invalid event data. */ }
  };
  listen("activity", receiveActivity);
  listen("activity_end", receiveActivity);
  listen("activity_delta", (event: MessageEvent<string>) => {
    try {
      const data = JSON.parse(event.data) as ActivityDelta;
      const run = activity.apply(data);
      if (!run) { recover(); return; }
      deliverActivity(data.epoch, run);
      const source = run.source;
      if (source?.channel === "webui" && source.kind === "user") touchSendWatchdog(source.session || DEFAULT_CHAT_ID);
    } catch { recover(); }
  });
  listen("activity_snapshot", (event: MessageEvent<string>) => {
    try {
      const data = JSON.parse(event.data) as ActivitySnapshot;
      if (data.epoch && typeof data.revision === "number" && Array.isArray(data.runs)) {
        pendingActivity.clear();
        activity.restore(data);
        useActivityStore.getState().restore(data);
        settleCompleted(data.runs);
      }
    } catch { /* Ignore invalid event data. */ }
  });

  listen("file_diff", (event) => {
    try {
      const data = JSON.parse(event.data) as SseFileDiffEvent;
      if (typeof data.path !== "string" || !data.path) return;
      useChangesStore.getState().record(data);
    } catch { /* Ignore invalid event data. */ }
  });

  listen("context_usage", (e) => {
    try {
      const data = JSON.parse(e.data) as SseContextUsageEvent;
      ctx.setContextUsage({
        tokens: data.tokens,
        tokens_estimated: data.tokens_estimated,
        threshold: data.threshold,
        window: data.window,
        percent: data.percent,
        cache_observable: data.cache_observable,
        cache_read_input_tokens: data.cache_read_input_tokens,
        cache_creation_input_tokens: data.cache_creation_input_tokens,
        cache_hit_rate: data.cache_hit_rate,
        reasoning_effort: data.reasoning_effort,
        ...(data.route && { route: data.route }),
      }, routeChatId(data));
    } catch { /* ignore */ }
  });

  // ── Plan 模式事件 ────────────────────────────────────────────
  listen("plan_submitted", (e) => {
    try {
      const data = JSON.parse(e.data) as SsePlanSubmittedEvent;
      const chatId = routeChatId(data);
      const plan: PlanRecord = {
        plan_id: data.plan_id,
        chat_id: chatId,
        goal: data.goal ?? "",
        steps: (data.steps ?? []).map((s) => ({
          index: s.index,
          content: s.content,
          status: s.status ?? "pending",
          note: s.note ?? "",
        })),
        files: data.files ?? "",
        risks: data.risks ?? "",
        status: "executing",
        created_at: data.ts ?? Date.now() / 1000,
        updated_at: Date.now() / 1000,
      };
      usePlanStore.getState().upsertPlan(plan);
      // 新 plan 出现时自动展开浮窗
      usePlanStore.getState().setPanelHidden(false);
      usePlanStore.getState().setPanelCollapsed(false);
    } catch { /* ignore */ }
  });

  listen("plan_step_updated", (e) => {
    try {
      const data = JSON.parse(e.data) as SsePlanStepUpdatedEvent;
      const chatId = routeChatId(data);
      // Web 会话计划同步到任务面板。
      usePlanStore.getState().updatePlanStep(
        chatId,
        data.plan_id,
        data.step_index,
        data.step_status,
        data.note,
      );
    } catch { /* ignore */ }
  });

  listen("plan_status_changed", (e) => {
    try {
      const data = JSON.parse(e.data) as SsePlanStatusChangedEvent;
      const chatId = routeChatId(data);
      const status = data.goal_status === "completed"
        ? "completed"
        : data.goal_status === "cancelled"
          ? "cancelled"
          : "executing";
      // 终态反馈由悬浮窗/活动条/聊天卡徽标承担，不再插入消息流通知
      usePlanStore.getState().updatePlanStatus(chatId, data.plan_id, status);
    } catch { /* ignore */ }
  });

  listen("plan_cancelled", (e) => {
    try {
      const data = JSON.parse(e.data) as SsePlanCancelledEvent;
      const chatId = routeChatId(data);
      usePlanStore.getState().updatePlanStatus(chatId, data.plan_id, "cancelled", data.reason);
    } catch { /* ignore */ }
  });

  listen("plan_deleted", (e) => {
    try {
      const data = JSON.parse(e.data) as SsePlanDeletedEvent;
      const chatId = routeChatId(data);
      usePlanStore.getState().removePlan(chatId, data.plan_id);
    } catch { /* ignore */ }
  });

  // ── 子代理事件 ───────────────────────────────────────────────
  listen("delegation_started", (e) => {
    try {
      const data = JSON.parse(e.data) as SseDelegationStartedEvent;
      const chatId = routeChatId(data);
      const node: DelegationNode = {
        delegation_id: data.delegation_id,
        chat_id: chatId,
        goal: data.goal ?? "",
        context_preview: data.context_preview ?? "",
        role: data.role ?? "leaf",
        task_index: data.task_index ?? 0,
        background: !!data.background,
        depth: data.depth ?? 0,
        model: data.model || undefined,
        agent: data.agent || undefined,
        status: "running",
        started_at: data.ts ?? Date.now() / 1000,
      };
      useDelegationStore.getState().upsertDelegation(node);
    } catch { /* ignore */ }
  });

  listen("delegation_progress", (e) => {
    try {
      const data = JSON.parse(e.data) as SseDelegationProgressEvent;
      const chatId = routeChatId(data);
      useDelegationStore.getState().updateProgress(chatId, data);
    } catch { /* ignore */ }
  });

  listen("delegation_resolved", (e) => {
    try {
      const data = JSON.parse(e.data) as SseDelegationResolvedEvent;
      const chatId = routeChatId(data);
      useDelegationStore.getState().resolveDelegation(
        chatId,
        data.delegation_id,
        !!data.success,
        data.output,
        data.error,
        !!data.cancelled,
      );
    } catch { /* ignore */ }
  });

  listen("ping", () => {});
  return () => {
    if (activityFrame != null) cancelAnimationFrame(activityFrame);
    clearTimeout(activityTimer);
    pendingActivity.clear();
  };
}
