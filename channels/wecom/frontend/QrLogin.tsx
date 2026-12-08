import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { CheckCircle, Loader2, QrCode } from "lucide-react";
import { Button, Modal } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api";
import { wecom } from "./api";

export default function QrLogin({ disabled, onDone }: { disabled: boolean; onDone: () => void }) {
  const { t } = useTranslation("channel-wecom");
  const [open, setOpen] = useState(false);
  const [qr, setQr] = useState("");
  const [done, setDone] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<{ id?: string; timer?: ReturnType<typeof setTimeout> } | null>(null);

  const discard = useCallback(() => {
    const session = active.current;
    active.current = null;
    clearTimeout(session?.timer);
    if (session?.id) void wecom.discard(session.id).catch(() => undefined);
  }, []);

  useEffect(() => discard, [discard]);

  async function start() {
    discard();
    setOpen(true);
    setQr("");
    setError("");
    setDone(false);
    const session: NonNullable<typeof active.current> = {};
    active.current = session;
    try {
      const { data } = await wecom.authorize();
      if (session !== active.current) {
        void wecom.discard(data.session_id).catch(() => undefined);
        return;
      }
      session.id = data.session_id;
      setQr(data.qr_png);
      let failures = 0;
      const poll = async () => {
        try {
          const { data: result } = await wecom.status(data.session_id);
          if (session !== active.current) return;
          failures = 0;
          if (result.status !== "wait") {
            setQr("");
            if (result.status === "confirmed") { setDone(true); onDone(); }
            else setError(result.error || t(result.status === "timeout" ? "expired" : "error"));
            discard();
            return;
          }
        } catch (err) {
          if (session !== active.current) return;
          if (++failures >= 3) {
            setError(apiErrorMessage(err, t("error")));
            setQr("");
            discard();
            return;
          }
        }
        session.timer = setTimeout(poll, 1500);
      };
      session.timer = setTimeout(poll, 1500);
    } catch (err) {
      if (session === active.current) setError(apiErrorMessage(err, t("error")));
    }
  }

  function close() {
    discard();
    setOpen(false);
    setQr("");
  }

  return <>
    <Button size="sm" disabled={disabled} onClick={() => void start()}><QrCode size={14} />{t("login")}</Button>
    <Modal open={open} onClose={close} title={t("title")} width="max-w-sm" footer={<>
      {error && <Button variant="primary" onClick={() => void start()}>{t("retry")}</Button>}
      <Button onClick={close}>{t("close")}</Button>
    </>}>
      <div className="flex flex-col items-center gap-3 text-center text-sm" aria-live="polite">
        {done ? <><CheckCircle className="text-ok" /><p>{t("done")}</p></>
          : error ? <p role="alert" className="text-danger wrap-anywhere">{error}</p>
          : qr ? <><img className="w-full max-w-56 bg-white" src={qr} alt={t("title")} /><p>{t("scan")}</p></>
          : <Loader2 className="animate-spin text-muted" />}
      </div>
    </Modal>
  </>;
}
