import { useTranslation } from "react-i18next";
import { ModelSelect, usePriorities } from "@/components/models/ModelSelect";
import { chatPreference, speedKey, temperatureKey } from "@/lib/reply-reasoning";
import { useChatStore } from "@/stores/chat-store";
import type { ModelPriorityItem } from "@/lib/types";

const supportsChat = (item: ModelPriorityItem) => item.supports_tools !== false;

export function useWorkspaceModel(chatId: string) {
  const query = usePriorities();
  const items = query.data?.chat?.filter(item => item.enabled !== false);
  const inherited = items?.some(item => item.is_reply_default !== undefined)
    ? items.find(item => item.is_reply_default)
    : items?.find(item => item.is_default) ?? items?.find(supportsChat) ?? items?.[0];
  const pinned = useChatStore(state => state.buckets[chatId]?.replyModel);
  const model = pinned ? items?.find(item => item.id === pinned && supportsChat(item)) : inherited;
  const choice = useChatStore(state => model && state.buckets[chatId]?.replyEfforts?.[model.id]);
  const speed = useChatStore(state => model && state.buckets[chatId]?.replySpeeds?.[speedKey(model)]);
  const temperature = useChatStore(state => model && state.buckets[chatId]?.replyTemperatures?.[temperatureKey(model)]);
  const missing = !!pinned && !model;
  const restricted = !pinned && !inherited && !!items?.some(item => item.is_reply_default === false);
  return {
    chatId, model, inherited, pinned, missing, restricted,
    preference: chatPreference(model, choice, !!pinned, speed, temperature),
  };
}

export function WorkspaceModel({ selection }: { selection: ReturnType<typeof useWorkspaceModel> }) {
  const { t } = useTranslation("models");
  const setModel = useChatStore(state => state.setReplyModel);
  const { chatId, pinned, inherited } = selection;
  return <ModelSelect key={chatId} modelType="chat" compact className="composer-model"
    allowEmpty value={pinned ?? ""} inheritedId={inherited?.id} accepts={supportsChat}
    emptyLabel={t("followRouting")} hint={t("sessionModelHint")}
    onChange={id => setModel(chatId, id)} />;
}
