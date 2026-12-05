import { lazy, Suspense, useState } from "react";
import { GitBranch } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button, Modal } from "@/components/ui";
import { useDialogSession } from "@/hooks/useDialogSession";

const ProjectGitPanel = lazy(() => import("./ProjectGitPanel"));

function VersionDialog({ done }: { done: () => void }) {
  const { t } = useTranslation("devops");
  const { close, surfaceProps } = useDialogSession(done);
  return <Modal {...surfaceProps} title={t("git.title")} width="max-w-4xl" onClose={close}>
    <Suspense fallback={<p role="status">{t("common:loading")}</p>}><ProjectGitPanel /></Suspense>
  </Modal>;
}

export default function ProjectGitTool() {
  const { t } = useTranslation("devops");
  const [open, setOpen] = useState(false);
  return <>
    <Button className="min-h-11" onClick={() => setOpen(true)}><GitBranch size={16} />{t("git.open")}</Button>
    {open && <VersionDialog done={() => setOpen(false)} />}
  </>;
}
