import { Suspense, useLayoutEffect, useRef, type ReactNode } from "react";
import { ArrowLeft, ChevronRight, type LucideIcon } from "lucide-react";
import { PageSkeleton } from "./AsyncState";
import { PagedList } from "./PagedList";
import "@/styles/resource-directory.css";

export function ResourceGrid({ children }: { children: ReactNode }) {
  return <div className="resource-grid">{children}</div>;
}

export function PagedResourceGrid<T>({ items, page, onPage, children }: {
  items: readonly T[]; page: number; onPage: (page: number) => void; children: (item: T) => ReactNode;
}) {
  return (
    <PagedList items={items} page={page} onPage={onPage} pageSize={24}>
      {visible => <ResourceGrid>{visible.map(children)}</ResourceGrid>}
    </PagedList>
  );
}

export function ResourceCard({ id, title, description, meta, icon: Icon, onOpen, actions }: {
  id: string; title: string; description?: string; meta?: ReactNode; icon: LucideIcon; onOpen: () => void; actions?: ReactNode;
}) {
  return <article className="resource-card">
    <button type="button" className="resource-trigger" data-resource-key={id} onClick={onOpen}>
      <span className="resource-icon"><Icon size={19} /></span>
      <span className="min-w-0 flex-1"><span className="block font-semibold text-heading wrap-anywhere">{title}</span>
        {description && <span className="mt-1 line-clamp-2 text-sm leading-relaxed text-muted wrap-anywhere">{description}</span>}</span>
      <ChevronRight size={16} className="resource-chevron" />
    </button>
    {(meta || actions) && <div className="resource-footer"><div className="min-w-0 flex-1 text-xs text-muted wrap-anywhere">{meta}</div>{actions}</div>}
  </article>;
}

export function ResourceDetail({ title, backLabel, onBack, meta, actions, children }: {
  title: string; backLabel: string; onBack: () => void; meta?: ReactNode; actions?: ReactNode; children: ReactNode;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => { heading.current?.focus({ preventScroll: true }); heading.current?.scrollIntoView({ block: "nearest" }); }, []);
  return <section className="resource-detail space-y-4">
    <button type="button" onClick={onBack} className="inline-flex min-h-10 items-center gap-2 rounded-md text-sm font-medium text-accent">
      <ArrowLeft size={16} />{backLabel}
    </button>
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0"><h2 ref={heading} tabIndex={-1} className="text-xl font-semibold tracking-tight text-heading outline-none wrap-anywhere">{title}</h2>
        {meta && <div className="mt-1 text-sm text-muted wrap-anywhere">{meta}</div>}</div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
    <Suspense fallback={<PageSkeleton />}>{children}</Suspense>
  </section>;
}
