import { useLayoutEffect, useRef, type ReactNode } from "react";
import { Pagination, totalPages } from "./Pagination";

export function PagedList<T>({ items, page, pageSize, onPage, children }: {
  items: readonly T[]; page: number; pageSize: number; onPage: (page: number) => void;
  children: (visible: readonly T[]) => ReactNode;
}) {
  const start = useRef<HTMLDivElement>(null);
  const refocus = useRef(false);
  const pages = totalPages(items.length, pageSize);
  const current = Number.isSafeInteger(page) ? Math.max(1, Math.min(page, pages)) : 1;
  useLayoutEffect(() => {
    if (!refocus.current) return;
    refocus.current = false;
    start.current?.focus({ preventScroll: true });
    start.current?.scrollIntoView({ block: "start" });
  }, [current]);
  return <div className="space-y-4">
    <div ref={start} tabIndex={-1} className="min-w-0 scroll-mt-3 outline-none">
      {children(items.slice((current - 1) * pageSize, current * pageSize))}
    </div>
    {pages > 1 && <Pagination page={current} total={items.length} pageSize={pageSize} onChange={next => {
      refocus.current = true;
      onPage(next);
    }} />}
  </div>;
}
