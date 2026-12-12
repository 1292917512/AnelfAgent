import { useShallow } from "zustand/react/shallow";
import { activeChatRun } from "@/lib/chat-activity";
import { useActivityStore } from "@/stores/activity-store";
import { useChatStore } from "@/stores/chat-store";
import { useDelegationStore } from "@/stores/delegation-store";

function usePendingWork(chatId: string) {
  const waiting = useChatStore((state) => state.buckets[chatId]?.sending ?? false);
  const background = useDelegationStore((state) => Object.values(state.delegations[chatId] ?? {}).some((item) => item.status === "running"));
  return { pending: waiting || background, background };
}

/** 活动行展示实时步骤。已确认送达的消息仍可能在执行。 */
export function useChatActivity() {
  const chatId = useChatStore((state) => state.activeChatId);
  const { pending, background } = usePendingWork(chatId);
  const run = useActivityStore((state) => activeChatRun(state.runs, chatId));
  return { run, background, busy: pending || !!run };
}

/** 输入区只订阅按钮状态，流式追加内容不触发草稿区重渲染。 */
export function useChatControls(chatId: string) {
  const { pending } = usePendingWork(chatId);
  const interrupting = useChatStore((state) => state.buckets[chatId]?.interruptPending ?? false);
  return useActivityStore(useShallow((state) => {
    const run = activeChatRun(state.runs, chatId);
    return {
      busy: pending || !!run,
      canStop: pending || !!run?.can_stop,
      stopping: interrupting || run?.control === "stopping",
    };
  }));
}
