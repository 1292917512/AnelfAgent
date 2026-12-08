import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { CheckCircle2, Download, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui";
import { apiErrorMessage } from "@/lib/api";
import type { ChannelSettingsProps } from "@/lib/channel-plugins";
import { wecom } from "./api";
import { useEmployee } from "./useEmployee";
import QrLogin from "./QrLogin";
import Contacts from "./Contacts";

export default function SetupPanel(props: ChannelSettingsProps) {
  const { items, value, apply, dirty, busy, status } = props;
  const { t } = useTranslation("channel-wecom");
  const setup = useQuery({
    queryKey: ["wecom-setup"], queryFn: wecom.setup, retry: false, throwOnError: false,
    refetchOnWindowFocus: false, refetchOnMount: "always",
  });
  const info = setup.data;
  const startup = items.find(i => i.tag === "startup");
  const disabledByEnvironment = !!startup && !startup.editable && !value(startup);
  const active = ["running", "starting", "reconnecting"].includes(status);
  const identify = !active && info?.ready && info.authorized && setup.isFetchedAfterMount && !setup.isFetching && !setup.isError;
  const employee = useEmployee(props, identify ? setup.dataUpdatedAt : 0);
  const [feedback, setFeedback] = useState<{ error: boolean; text: string } | null>(null);
  const check = useMutation({ mutationFn: wecom.check, retry: false });
  const refresh = () => { setFeedback(null); check.reset(); void setup.refetch(); };
  const install = useMutation({ mutationFn: wecom.install, retry: false, onSuccess: refresh });
  const pending = busy || setup.isFetching || install.isPending || check.isPending || employee.loading || !!info?.installing;
  const get = (tag: string) => {
    const item = items.find(i => i.tag === tag);
    return item ? value(item) : undefined;
  };
  const probe = {
    name: String(get("name") || ""), userid: String(get("identity") || ""),
    peers: String(get("peers") || ""), groups: Boolean(get("groups")),
  };
  const valid = probe.groups || !!probe.peers.trim();
  const relevant = JSON.stringify(check.variables) === JSON.stringify(probe);
  const save = async (connect: boolean) => {
    setFeedback(null);
    try {
      await apply(connect);
      setFeedback({ error: false, text: t(connect ? "requested" : "saved") });
    } catch (error) {
      const next = await setup.refetch();
      setFeedback({ error: true, text: next.data?.connection_error || apiErrorMessage(error, t("error")) });
      return;
    }
    void setup.refetch();
  };
  const issue = install.error || setup.error;
  const canConnect = !disabledByEnvironment && info?.ready && info.authorized && valid &&
    !employee.conflict && !(relevant && check.isError);
  return <section className="min-w-0 space-y-4 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p className="text-muted">{t("hint")}</p>
      <Button size="sm" disabled={install.isPending || setup.isFetching} onClick={() => { install.reset(); refresh(); }}>
        <RefreshCw size={14} />{t("refresh")}
      </Button>
    </div>
    <div className="grid gap-3 lg:grid-cols-3">
      <div className="min-w-0 space-y-2 rounded-xl border border-border p-3">
        <h4 className="font-semibold text-heading">{t("runtime")}</h4>
        <p className="text-xs text-muted">
          {!info ? t("unknown") : info.version ? `${info.version} · ${t("source." + info.source)}` : t("missing")}
        </p>
        {info && !info.ready && <p className="text-xs text-muted">{t(info.supported ? "installHint" : "unsupported")}</p>}
        {info?.supported && !info.ready && <Button size="sm" disabled={pending || active}
          onClick={() => install.mutate()}><Download size={14} />
          {t(install.isPending || info.installing ? "installing" : info.installed ? "repair" : "install")} {info.recommended}
        </Button>}
        {info?.ready && <span className="inline-flex items-center gap-1 text-xs text-ok"><CheckCircle2 size={14} />{t("ready")}</span>}
      </div>
      <div className="min-w-0 space-y-2 rounded-xl border border-border p-3">
        <h4 className="font-semibold text-heading">{t("account")}</h4>
        <p className="text-xs text-muted">{t(!info?.ready ? "unknown" : info.authorized ? "signed" : "unsigned")}</p>
        {employee.loading && <p role="status" className="text-xs text-muted">{t("identifying")}</p>}
        {employee.member && !employee.conflict && <p role="status" className="wrap-anywhere text-xs text-ok">
          {employee.member.name ? t("recognized", { name: employee.member.name }) : t("recognizedId")}
        </p>}
        {employee.failed && !probe.userid.trim() && <p className="text-xs text-warn" role="status">{t("chooseSelf")}</p>}
        {employee.member && employee.conflict && <>
          <p role="alert" className="wrap-anywhere text-xs text-warn">
            {employee.member.name && <strong>{employee.member.name} </strong>}{t("differentAccount")}
          </p>
          {items.find(item => item.tag === "identity")?.editable && <Button size="sm" disabled={pending}
            onClick={() => employee.member && employee.chooseSelf(employee.member)}>{t("useAccount")}</Button>}
        </>}
        <QrLogin disabled={!info?.ready || pending || active} onDone={refresh} />
        {active && <p className="text-xs text-muted">{t("disconnect")}</p>}
      </div>
      <div className="min-w-0 space-y-2 rounded-xl border border-border p-3">
        <h4 className="font-semibold text-heading">{t("permissions")}</h4>
        <p className="text-xs text-muted">{t("onlyGroup")}</p>
        <Button size="sm" disabled={!info?.authorized || pending || !valid} loading={check.isPending}
          onClick={() => check.mutate(probe)}>{t("check")}</Button>
        {relevant && check.isSuccess && <p role="status" className="text-xs text-ok">{t("passed")}</p>}
      </div>
    </div>
    {disabledByEnvironment && <p role="status" className="text-warn">{t("envDisabled")}</p>}
    {!dirty && !feedback && info?.connection_error && <p role="alert" className="text-danger">{info.connection_error}</p>}
    {issue && <p role="alert" className="text-danger">{apiErrorMessage(issue, t("error"))}</p>}
    {!issue && info?.issue && <p role="status" className="text-warn">{info.issue}</p>}
    {relevant && check.error && <p role="alert" className="text-danger">{apiErrorMessage(check.error, t("error"))}</p>}
    {info?.authorized && <Contacts {...props} chooseSelf={employee.chooseSelf} />}
    <h4 className="font-semibold text-heading">{t("options")}</h4>
    <div className="grid min-w-0 gap-4 md:grid-cols-2">{items.map(item =>
      props.field(item, t("field." + item.key.replace(/^wecom_/, ""), { defaultValue: item.description })))}</div>
    {!valid && <p className="text-warn">{t("needScope")}</p>}
    <div className="flex flex-wrap items-center gap-2">
      <Button size="sm" disabled={pending || !dirty} onClick={() => void save(false)}>{t("save")}</Button>
      {!active && <Button size="sm" variant="primary" disabled={pending || !canConnect}
        onClick={() => void save(true)}>{t("connect")}</Button>}
      {feedback && <span role="status" className={feedback.error ? "text-danger" : "text-ok"}>{feedback.text}</span>}
    </div>
  </section>;
}
