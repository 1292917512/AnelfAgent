import { useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { AlertCircle, CheckCircle, Loader2 } from "lucide-react";
import { apiErrorMessage } from "@/lib/api";
import { acfunApi } from "../api";

type Phase = "idle" | "submitting" | "success" | "error";

/** 账密登录面板：账号/密码 + 可选图形验证码（点击刷新） */
export function PasswordPanel({ onLoggedIn }: { onLoggedIn: () => void }) {
  const { t } = useTranslation("channel-acfun");
  const formId = useId();
  const [phase, setPhase] = useState<Phase>("idle");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [captcha, setCaptcha] = useState("");
  const [captchaImage, setCaptchaImage] = useState("");
  const [captchaKey, setCaptchaKey] = useState("");
  const [showCaptcha, setShowCaptcha] = useState(false);
  const [captchaLoading, setCaptchaLoading] = useState(false);
  const [error, setError] = useState("");

  const fetchCaptcha = async () => {
    if (captchaLoading) return;
    setCaptchaLoading(true);
    try {
      const { data } = await acfunApi.captcha();
      setCaptchaImage(data.image);
      setCaptchaKey(data.key);
      setCaptcha("");
      setShowCaptcha(true);
    } catch (e) {
      setError(apiErrorMessage(e, t("captchaFailed")));
    } finally {
      setCaptchaLoading(false);
    }
  };

  const submit = async () => {
    if (!username.trim() || !password || phase === "submitting") return;
    setPhase("submitting");
    setError("");
    try {
      const { data } = await acfunApi.login({
        username: username.trim(),
        password,
        key: captchaKey || undefined,
        captcha: captcha || undefined,
      });
      if (data.success) {
        setPhase("success");
        setPassword("");
        setCaptcha("");
        onLoggedIn();
      } else {
        setPhase("error");
        setError(data.error_msg ?? "");
        if (data.need_captcha || (data.error_msg ?? "").includes("验证码")) {
          fetchCaptcha();
        }
      }
    } catch (e) {
      setPhase("error");
      setError(apiErrorMessage(e, t("failed")));
    }
  };

  return (
    <div className="space-y-3">
      <div className="space-y-1">
        <label htmlFor={formId + "-username"} className="text-xs text-muted">{t("username")}</label>
        <input
          id={formId + "-username"}
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          placeholder={t("usernamePlaceholder")}
          autoComplete="username"
          className="w-full px-3 py-2 text-sm rounded-md border border-border bg-secondary text-foreground placeholder:text-muted focus:outline-none focus:border-accent"
        />
      </div>
      <div className="space-y-1">
        <label htmlFor={formId + "-password"} className="text-xs text-muted">{t("password")}</label>
        <input
          type="password"
          id={formId + "-password"}
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && submit()}
          placeholder={t("passwordPlaceholder")}
          autoComplete="current-password"
          className="w-full px-3 py-2 text-sm rounded-md border border-border bg-secondary text-foreground placeholder:text-muted focus:outline-none focus:border-accent"
        />
      </div>

      {showCaptcha ? (
        <div className="space-y-1">
          <label htmlFor={formId + "-captcha"} className="text-xs text-muted">{t("captcha")}</label>
          <div className="flex items-center gap-2">
            <input
              id={formId + "-captcha"}
              value={captcha}
              onChange={(e) => setCaptcha(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && submit()}
              placeholder={t("captchaPlaceholder")}
              className="min-w-0 flex-1 px-3 py-2 text-sm rounded-md border border-border bg-secondary text-foreground placeholder:text-muted focus:outline-none focus:border-accent"
            />
            {captchaImage && (
              <button aria-label={t("captchaRefresh")} onClick={() => void fetchCaptcha()} disabled={captchaLoading} className="shrink-0">
                <img src={captchaImage} alt={t("captcha")} className="h-10 max-w-28 rounded-md border border-border bg-white object-contain" />
              </button>
            )}
          </div>
        </div>
      ) : (
        <button
          onClick={fetchCaptcha}
          disabled={captchaLoading}
          className="min-h-10 text-xs text-muted hover:text-foreground transition-colors flex items-center gap-1"
        >
          {captchaLoading && <Loader2 size={11} className="animate-spin" />}
          {t("getCaptcha")}
        </button>
      )}

      {phase === "success" && (
        <p className="flex items-center gap-1.5 text-xs text-ok">
          <CheckCircle size={14} /> {t("success")}
        </p>
      )}
      {phase === "error" && (
        <p className="flex items-center gap-1.5 text-xs text-danger">
          <AlertCircle size={14} /> {t("failed")}
          {error ? `: ${error}` : ""}
        </p>
      )}
      <p className="text-[11px] text-muted">{t("hint")}</p>

      <div className="flex justify-end">
        <button
          onClick={submit}
          disabled={phase === "submitting" || !username.trim() || !password}
          className="flex min-h-11 items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-accent text-primary-foreground hover:opacity-90 transition-all disabled:opacity-50"
        >
          {phase === "submitting" && <Loader2 size={12} className="animate-spin" />}
          {phase === "submitting" ? t("loggingIn") : t("submit")}
        </button>
      </div>
    </div>
  );
}
