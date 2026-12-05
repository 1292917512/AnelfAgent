import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import { weixinQrApi } from "../api";
import { Button, Modal } from "@/components/ui";
import { QrCode, RefreshCw, CheckCircle, Loader2, AlertCircle } from "lucide-react";

type Phase = "idle" | "loading" | "wait" | "scaned" | "confirmed" | "timeout" | "error";

/**
 * 微信扫码登录 — 点击按钮弹出二维码，扫码确认后凭据自动写入配置并启动频道。
 */
export default function WeixinQrLogin({ compact = false }: { compact?: boolean }) {
  const { t } = useTranslation("channel-weixin");
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>("idle");
  const [qrPng, setQrPng] = useState("");
  const [qrUrl, setQrUrl] = useState("");
  const [accountId, setAccountId] = useState("");
  const [error, setError] = useState("");
  const [refreshed, setRefreshed] = useState(false);
  const sessionRef = useRef<string | null>(null);
  const generationRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const pollingRef = useRef(false);
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const stopPolling = useCallback(() => {
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const clearRefreshTimer = useCallback(() => {
    if (refreshTimerRef.current) {
      clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = null;
    }
  }, []);

  const discardSession = useCallback(() => {
    generationRef.current += 1;
    stopPolling();
    clearRefreshTimer();
    const sid = sessionRef.current;
    sessionRef.current = null;
    if (sid) weixinQrApi.discard(sid).catch(() => undefined);
  }, [stopPolling, clearRefreshTimer]);

  const start = async () => {
    discardSession();
    const generation = generationRef.current;
    setPhase("loading");
    setError("");
    setAccountId("");
    setRefreshed(false);
    try {
      const { data } = await weixinQrApi.start();
      if (generation !== generationRef.current) {
        weixinQrApi.discard(data.session_id).catch(() => undefined);
        return;
      }
      sessionRef.current = data.session_id;
      setQrPng(data.qr_png);
      setQrUrl(data.qr_url);
      setPhase("wait");
      timerRef.current = setInterval(poll, 1500);
    } catch (e) {
      if (generation !== generationRef.current) return;
      setPhase("error");
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const poll = async () => {
    const sid = sessionRef.current;
    if (!sid || pollingRef.current) return;
    pollingRef.current = true;
    try {
      const { data } = await weixinQrApi.status(sid);
      if (sessionRef.current !== sid) return;
      if (data.qr_png) {
        setQrPng(data.qr_png);
        setQrUrl(data.qr_url ?? "");
      }
      if (data.refreshed) {
        setRefreshed(true);
        clearRefreshTimer();
        refreshTimerRef.current = setTimeout(() => setRefreshed(false), 4000);
      }
      switch (data.status) {
        case "scaned":
          setPhase("scaned");
          break;
        case "confirmed":
          setPhase("confirmed");
          setAccountId(data.account_id ?? "");
          stopPolling();
          sessionRef.current = null;
          queryClient.invalidateQueries({ queryKey: ["adapters"] });
          queryClient.invalidateQueries({ queryKey: ["adapterConfigs"] });
          break;
        case "timeout":
          setPhase("timeout");
          setError(data.error ?? "");
          discardSession();
          break;
        case "error":
          setPhase("error");
          setError(data.error ?? "");
          discardSession();
          break;
        default:
          setPhase((p) => (p === "scaned" ? p : "wait"));
      }
    } catch {
      // 单次轮询失败静默，下一轮重试
    } finally {
      pollingRef.current = false;
    }
  };

  const close = () => {
    discardSession();
    setOpen(false);
    setPhase("idle");
  };

  useEffect(() => discardSession, [discardSession]);

  return (
    <>
      <Button size="sm" className={compact ? "px-2 text-ok" : "text-ok"} title={t("qrLogin")}
        onClick={() => { setOpen(true); void start(); }}>
        <QrCode size={14} />{t("qrLogin")}
      </Button>
      <Modal open={open} onClose={close} title={t("qrTitle")} width="max-w-sm"
        footer={<>
          {(phase === "error" || phase === "timeout") && <Button variant="primary" onClick={() => void start()}>
            <RefreshCw size={14} />{t("qrRetry")}
          </Button>}
          <Button onClick={close}>{t("qrClose")}</Button>
        </>}>
        <div className="flex flex-col items-center gap-3">
          <div className="aspect-square w-full max-w-60 rounded-md border border-border bg-white flex items-center justify-center overflow-hidden">
            {phase === "loading" ? (
              <Loader2 size={28} className="animate-spin text-muted" />
            ) : qrPng ? (
              <img src={qrPng} alt={t("qrTitle")} className="w-full h-full object-contain" />
            ) : (
              <AlertCircle size={28} className="text-danger" />
            )}
          </div>

          {refreshed && (
            <p className="flex items-center gap-1 text-[11px] text-warn">
              <RefreshCw size={12} /> {t("qrRefreshing")}
            </p>
          )}

          <div className="min-w-0 max-w-full text-center space-y-1">
            {phase === "wait" && (
              <p className="text-xs text-muted">{t("qrWaiting")}</p>
            )}
            {phase === "scaned" && (
              <p className="text-xs text-warn">{t("qrScanned")}</p>
            )}
            {phase === "confirmed" && (
              <p className="flex items-center justify-center gap-1 text-xs text-ok">
                <CheckCircle size={14} />
                {t("qrSuccess")}
                {accountId && (
                  <span className="wrap-anywhere font-mono text-xs">
                    {t("qrAccount")}: {accountId}
                  </span>
                )}
              </p>
            )}
            {(phase === "error" || phase === "timeout") && (
              <p className="text-xs text-danger">
                {phase === "timeout" ? t("qrTimeout") : t("qrError")}
                {error ? `: ${error}` : ""}
              </p>
            )}
            {(phase === "wait" || phase === "scaned" || phase === "loading") && (
              <p className="text-[11px] text-muted">{t("qrHint")}</p>
            )}
            {qrUrl && phase !== "confirmed" && (
              <p className="text-[10px] text-muted break-all font-mono">{qrUrl}</p>
            )}
          </div>
        </div>
      </Modal>
    </>
  );
}
