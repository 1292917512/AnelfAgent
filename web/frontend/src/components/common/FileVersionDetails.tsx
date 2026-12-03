import { useTranslation } from "react-i18next";

export function FileVersionDetails({ recorded, current }: { recorded: string; current?: string }) {
  const { t } = useTranslation("memory");
  return <details className="break-all text-xs text-muted">
    <summary className="cursor-pointer">{t("navigation.versions")}</summary>
    <dl><dt>{t("navigation.recordedVersion")}</dt><dd>{recorded}</dd>
      {current && <><dt>{t("navigation.currentVersion")}</dt><dd>{current}</dd></>}</dl>
  </details>;
}
