import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { AlertCircle, CheckCircle, Loader2, RefreshCw } from "lucide-react";
import { apiErrorMessage } from "@/lib/api";
import { Button } from "@/components/ui";
import { acfunApi } from "../api";

type QrPhase = "loading" | "wait" | "scaned" | "confirmed" | "timeout" | "error";

export function QrPanel({ onLoggedIn }: { onLoggedIn: () => void }) {
  const { t } = useTranslation("channel-acfun");
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<QrPhase>("loading");
  const [qrPng, setQrPng] = useState("");
  const [error, setError] = useState("");
  const [account, setAccount] = useState("");

  useEffect(() => {
    let closed = false;
    let session: string | null = null;
    let timer: ReturnType<typeof setTimeout>;
    const release = () => {
      clearTimeout(timer);
      if (session) void acfunApi.qrDiscard(session).catch(() => undefined);
      session = null;
    };
    const schedule = () => { timer = setTimeout(poll, 1500); };
    const poll = async () => {
      if (!session || closed) return;
      try {
        const { data } = await acfunApi.qrStatus(session);
        if (closed) return;
        if (data.status === "confirmed" && data.success !== false) {
          session = null;
          setPhase("confirmed");
          setAccount(data.username ?? "");
          onLoggedIn();
          return;
        }
        if (data.status === "error" || data.status === "timeout" || data.status === "confirmed") {
          release();
          setPhase(data.status === "timeout" ? "timeout" : "error");
          setError(data.error ?? "");
          return;
        }
        if (data.status === "scaned") setPhase("scaned");
      } catch {
        // 网络暂时不可用时继续查询同一次扫码会话。
      }
      if (!closed) schedule();
    };
    setPhase("loading");
    setError("");
    setAccount("");
    void acfunApi.qrStart().then(({ data }) => {
      session = data.session_id;
      if (closed) { release(); return; }
      setQrPng(data.qr_png);
      setPhase("wait");
      schedule();
    }).catch(error => {
      if (closed) return;
      setPhase("error");
      setError(apiErrorMessage(error, t("failed")));
    });
    return () => { closed = true; release(); };
  }, [attempt, onLoggedIn, t]);

  return (
    <div className="flex flex-col items-center gap-3">
      <div className="aspect-square w-full max-w-56 rounded-md border border-border bg-white flex items-center justify-center overflow-hidden">
        {phase === "loading" ? (
          <Loader2 size={26} className="animate-spin text-muted" />
        ) : qrPng ? (
          <img src={qrPng} alt={t("qrTab")} className="w-full h-full object-contain" />
        ) : (
          <AlertCircle size={26} className="text-danger" />
        )}
      </div>
      <div className="max-w-full text-center space-y-1 min-h-[32px]">
        {phase === "wait" && <p className="text-xs text-muted">{t("qrWaiting")}</p>}
        {phase === "scaned" && <p className="text-xs text-warn">{t("qrScanned")}</p>}
        {phase === "confirmed" && (
          <p className="flex items-center justify-center gap-1 text-xs text-ok">
            <CheckCircle size={14} />
            {t("success")}
            {account && <span className="font-mono text-[10px] wrap-anywhere">{account}</span>}
          </p>
        )}
        {(phase === "error" || phase === "timeout") && (
          <p className="text-xs text-danger">
            {phase === "timeout" ? t("qrExpired") : t("failed")}
            {error ? `: ${error}` : ""}
          </p>
        )}
        {(phase === "wait" || phase === "scaned") && (
          <p className="text-[11px] text-muted">{t("qrHint")}</p>
        )}
      </div>
      {(phase === "error" || phase === "timeout") && (
        <Button variant="primary" size="sm" onClick={() => setAttempt(value => value + 1)}>
          <RefreshCw size={14} />{t("qrRetry")}
        </Button>
      )}
    </div>
  );
}
