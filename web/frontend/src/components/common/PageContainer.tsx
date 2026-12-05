import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { findRoute } from "@/lib/navigation";
import { cn } from "@/lib/utils";

export function PageContainer({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn("page-container", className)}>{children}</div>;
}

export function PageHeader({ icon, title, subtitle, actions }: {
  icon?: ReactNode; title: ReactNode; subtitle?: ReactNode; actions?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div className="page-heading">
        {icon && <span aria-hidden="true" className="page-heading-icon">{icon}</span>}
        <div className="min-w-0">
          <h1 className="text-heading">{title}</h1>
          {subtitle && <p className="mt-1 max-w-3xl text-sm leading-relaxed text-muted">{subtitle}</p>}
        </div>
      </div>
      {actions && <div className="page-header-actions flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}

export function PageIntro({ actions }: { actions?: ReactNode }) {
  const { t } = useTranslation("nav");
  const route = findRoute(useLocation().pathname);
  if (!route) return null;
  return <PageHeader icon={<route.icon />} title={t(route.label)} subtitle={route.description ? t(route.description) : route.label.includes(":") ? undefined : t(`descriptions.${route.label}`)} actions={actions} />;
}
