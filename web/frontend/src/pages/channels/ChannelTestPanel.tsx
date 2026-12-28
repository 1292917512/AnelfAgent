import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { adaptersApi, apiErrorMessage } from "@/lib/api";
import { isChannelHidden } from "@/lib/channel-plugins";
import type { AdapterInfo } from "@/lib/types";
import { Card } from "@/components/common/Card";
import { Button, Input, Select, Textarea } from "@/components/ui";
import { cn } from "@/lib/utils";
import {
  Activity,
  Bot,
  CheckCircle,
  FlaskConical,
  Send,
  XCircle,
  Zap,
} from "lucide-react";

/** 频道接口测试面板：健康检查 + 真实消息发送 + 能力查看 */
export function ChannelTestPanel({ initialKey = "" }: { initialKey?: string }) {
  const { t } = useTranslation("channels");
  const [selectedKey, setSelectedKey] = useState<string>(initialKey);
  const { data } = useQuery({
    queryKey: ["adapters"],
    queryFn: () => adaptersApi.list().then((r) => r.data),
    refetchInterval: 10000,
  });

  const adapters: AdapterInfo[] = (data?.adapters ?? []).filter(
    (a) => !isChannelHidden(a.key),
  );
  const running = adapters.filter((a) => a.status === "running");
  const selected = adapters.find((a) => a.key === selectedKey) ?? null;

  return (
    <div className="space-y-4">
      <p className="text-xs text-muted">{t("test.desc")}</p>

      {/* 通道选择 */}
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor="test-channel" className="text-xs font-medium text-muted flex items-center gap-1.5">
          <FlaskConical size={14} /> {t("test.selectChannel")}
        </label>
        <Select
          id="test-channel"
          value={selectedKey}
          onChange={(e) => setSelectedKey(e.target.value)}
          className="w-full sm:w-auto sm:min-w-48 sm:max-w-full"
        >
          <option value="">{t("test.selectPlaceholder")}</option>
          {adapters.map((a) => (
            <option key={a.key} value={a.key}>
              {a.name}（{a.status_display}）
            </option>
          ))}
        </Select>
      </div>

      {running.length === 0 && (
        <p className="text-xs text-warn">{t("test.noRunning")}</p>
      )}

      {selected && <ChannelChecks key={selected.key} selected={selected} />}
    </div>
  );
}

function ChannelChecks({ selected }: { selected: AdapterInfo }) {
  const { t } = useTranslation("channels");
  const [chatId, setChatId] = useState("");
  const [text, setText] = useState("");
  const healthRequest = useMutation({
    mutationFn: () => adaptersApi.testHealth(selected.key).then(response => response.data),
  });
  const retryRequest = useMutation({
    mutationFn: () => adaptersApi.retryInbound(selected.key).then(response => response.data),
    onSuccess: () => healthRequest.mutate(),
  });
  const sendRequest = useMutation({
    mutationFn: () => adaptersApi.testSend(selected.key, { chat_id: chatId.trim(), text: text.trim() }).then(response => response.data),
  });
  const health = healthRequest.data;
  const sendResult = sendRequest.data;
  const uncertain = ["unknown", "pending", "partial"].includes(sendResult?.outcome ?? "");
  const sendState = sendResult?.success ? "sendSuccess" : sendResult?.outcome === "pending" ? "sendAccepted"
    : sendResult?.outcome === "partial" ? "sendPartial" : uncertain ? "sendUnconfirmed" : "sendFailed";
  const receiptIds = sendResult?.message_ids?.join(", ") || sendResult?.message_id;
  const capabilities = health?.capabilities ?? selected.capabilities ?? [];

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      {/* 健康检查 */}
      <Card
        title={t("test.healthTitle")}
        actions={
          <Button variant="primary" size="sm" onClick={() => healthRequest.mutate()} loading={healthRequest.isPending}>
            <Activity size={14} /> {t("test.runHealth")}
          </Button>
        }
      >
        {healthRequest.isError && <p role="alert" className="text-sm text-danger">{apiErrorMessage(healthRequest.error, t("common:requestFailed"))}</p>}
        {healthRequest.isIdle && (
          <p className="text-sm text-muted">{t("test.notTested")}</p>
        )}
        {health && (
          <div className="space-y-3">
            {health.error && !health.running ? (
              <div className="flex items-center gap-2 text-sm text-warn">
                <XCircle size={15} /> {health.error}
              </div>
            ) : (
              <>
                <div className={cn(
                  "flex items-center gap-2 px-3 py-2.5 rounded-md text-sm border",
                  health.healthy
                    ? "bg-ok-subtle text-ok border-[rgba(34,197,94,0.3)]"
                    : "bg-danger-subtle text-danger border-[rgba(239,68,68,0.3)]",
                )}>
                  {health.healthy ? <CheckCircle size={15} /> : <XCircle size={15} />}
                  <span className="font-medium">
                    {health.healthy ? t("test.healthy") : t("test.unhealthy")}
                  </span>
                  {health.latency_ms != null && (
                    <span className="ml-auto text-xs opacity-80">
                      {t("test.latency")}: {Math.round(health.latency_ms)} ms
                    </span>
                  )}
                </div>
                {health.health_detail && (
                  <p className="text-xs text-muted font-mono break-all">{health.health_detail}</p>
                )}
                {health.inbox?.last_processed_at && (
                  <p className="text-xs text-muted">
                    {t("test.lastProcessed")} {new Date(health.inbox.last_processed_at * 1000).toLocaleString()}
                  </p>
                )}
                {health.inbox?.last_receipt_at && (
                  <p className="text-xs text-muted">
                    {t("test.lastReceipt")} {new Date(health.inbox.last_receipt_at * 1000).toLocaleString()}
                  </p>
                )}
                {health.inbox && health.inbox.retrying > 0 && (
                  <Button size="sm" loading={retryRequest.isPending} onClick={() => retryRequest.mutate()}>
                    {t("test.retryInbound")}
                  </Button>
                )}
                {retryRequest.isError && <p role="alert">{apiErrorMessage(retryRequest.error, t("common:requestFailed"))}</p>}
                {retryRequest.isSuccess && <p role="status">{t("test.retryCount", { count: retryRequest.data.scheduled })}</p>}
                {health.last_error && (
                  <p className="text-xs text-danger break-all">
                    {t("test.lastError")}: {health.last_error}
                  </p>
                )}
                {health.self_info && (
                  <div className="flex items-center gap-2 text-xs text-muted">
                    <Bot size={14} />
                    <span>{t("test.botIdentity")}:</span>
                    <span className="text-foreground font-medium">
                      {health.self_info.user_name || health.self_info.user_id}
                    </span>
                    <span className="opacity-70">({health.self_info.platform})</span>
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </Card>

      {/* 发送测试消息 */}
      <Card title={t("test.sendTitle")}>
        <div className="space-y-3">
          <div>
            <label htmlFor="channel-test-chat" className="block text-xs text-muted mb-1">{t("test.chatId")}</label>
            <Input
              id="channel-test-chat"
              value={chatId}
              onChange={(e) => setChatId(e.target.value)}
              placeholder={t("test.chatIdPlaceholder")}
              className="w-full"
            />
          </div>
          <div>
            <label htmlFor="channel-test-message" className="block text-xs text-muted mb-1">{t("test.messageText")}</label>
            <Textarea
              id="channel-test-message"
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder={t("test.messagePlaceholder")}
              rows={3}
              className="w-full"
            />
          </div>
          <div className="flex items-center gap-3">
            <Button
              variant="primary"
              size="sm"
              onClick={() => sendRequest.mutate()}
              disabled={!chatId.trim() || !text.trim() || selected.status !== "running"}
              loading={sendRequest.isPending}
            >
              <Send size={14} /> {t("test.send")}
            </Button>
            {sendRequest.isError && <p role="alert" className="text-sm text-danger">{apiErrorMessage(sendRequest.error, t("common:requestFailed"))}</p>}
            {sendResult && (
              <div role="status" className="min-w-0 space-y-1 break-words text-xs">
                <div className={cn("flex items-center gap-1.5",
                  sendResult.success ? "text-ok" : uncertain ? "text-warn" : "text-danger",
                )}>
                  {sendResult.success ? <CheckCircle size={14} /> : <XCircle size={14} />}
                  {t(`test.${sendState}`)}
                  {sendResult.status && ` · ${sendResult.status}`}
                  {receiptIds && ` · ${t("test.messageId")} ${receiptIds}`}
                </div>
                {sendResult.relay_from && <p>{t("test.relayFrom")} {sendResult.relay_from}</p>}
                {sendResult.resolved_target_id && (
                  <p className="text-muted">
                    {sendResult.channel_id && <>{sendResult.channel_id} · </>}
                    {sendResult.resolved_channel_type === "group" ? t("test.group") : t("test.private")}
                    {" "}{sendResult.resolved_target_id}
                    {sendResult.session_id && ` · ${t("test.topic")} ${sendResult.session_id}`}
                  </p>
                )}
                {(sendResult.warning || sendResult.error) && <p>{sendResult.warning || sendResult.error}</p>}
              </div>
            )}
          </div>
        </div>
      </Card>

      {/* 通道能力 */}
      <Card title={t("test.capabilitiesTitle")} className="lg:col-span-2">
        {capabilities.length === 0 ? (
          <p className="text-sm text-muted">{t("test.noCapabilities")}</p>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {capabilities.map((cap) => (
              <span
                key={cap}
                className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] bg-secondary text-muted border border-border"
              >
                <Zap size={11} className="text-accent" />
                {t(`cap.${cap}`, { defaultValue: cap })}
              </span>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}
