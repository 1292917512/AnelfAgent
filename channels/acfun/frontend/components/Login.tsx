import { useCallback, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle, KeyRound, LogIn, LogOut, QrCode } from "lucide-react";
import { apiErrorMessage } from "@/lib/api";
import { cn } from "@/lib/utils";
import { Button, Modal } from "@/components/ui";
import { TabBar } from "@/components/common/TabBar";
import { acfunApi } from "../api";
import { PasswordPanel } from "./PasswordPanel";
import { QrPanel } from "./QrPanel";

type LoginTab = "qr" | "password";

/**
 * AcFun 账号登录 — 扫码登录（推荐）/ 账号密码（含图形验证码）双通道。
 * 登录成功后凭据自动落盘（数据目录）并启动频道；已登录展示当前账号，可退出。
 */
export default function AcfunLogin({ compact = false }: { compact?: boolean }) {
  const { t } = useTranslation("channel-acfun");
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<LoginTab>("qr");
  const [loggingOut, setLoggingOut] = useState(false);
  const [error, setError] = useState("");

  const { data: status, refetch } = useQuery({
    queryKey: ["acfunLoginStatus"],
    queryFn: async () => (await acfunApi.status()).data,
    staleTime: 30_000,
  });

  const refreshChannelViews = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["adapters"] });
    queryClient.invalidateQueries({ queryKey: ["adapterConfigs"] });
    queryClient.invalidateQueries({ queryKey: ["acfunLoginStatus"] });
  }, [queryClient]);

  const logout = async () => {
    if (loggingOut) return;
    setLoggingOut(true);
    setError("");
    try {
      await acfunApi.logout();
      refreshChannelViews();
    } catch (e) {
      setError(apiErrorMessage(e, t("failed")));
    } finally {
      setLoggingOut(false);
    }
  };

  const close = () => setOpen(false);
  const logined = Boolean(status?.logined);

  return (
    <>
      <Button size="sm" title={t("login")} className={cn(compact && "px-2", logined && "text-ok")}
        onClick={() => { setOpen(true); void refetch(); }}>
        {logined ? <CheckCircle size={14} /> : <LogIn size={14} />}
        {logined ? status?.username || t("login") : t("login")}
      </Button>
      <Modal open={open} onClose={close} title={t("loginTitle")} width="max-w-md"
        footer={<Button onClick={close}>{t("close")}</Button>}>
        <div className="space-y-4">
          {logined && status && <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-ok-subtle p-3 text-sm text-ok">
            <span className="min-w-0 wrap-anywhere">{t("currentAccount")}: {status.username}
              {status.uid && <span className="ml-2 font-mono text-xs">uid={status.uid}</span>}
            </span>
            <Button size="sm" onClick={() => void logout()} loading={loggingOut} className="text-danger">
              <LogOut size={14} />{t("logout")}
            </Button>
          </div>}
          <TabBar fill activeTab={tab} onChange={setTab}
            tabs={[{ key: "qr", label: t("qrTab"), icon: QrCode }, { key: "password", label: t("pwdTab"), icon: KeyRound }]} />
          {error && <p role="alert" className="text-sm text-danger">{error}</p>}
          {open && (tab === "qr" ? <QrPanel onLoggedIn={refreshChannelViews} /> : <PasswordPanel onLoggedIn={refreshChannelViews} />)}
        </div>
      </Modal>
    </>
  );
}
