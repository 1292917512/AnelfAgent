import { Suspense, type ReactNode } from "react";
import { PageSkeleton } from "./AsyncState";
import { SectionBoundary } from "./SectionBoundary";

/** 保留页头和导航，在当前页签内展示加载、错误和恢复状态。 */
export function TabContent({ active, children }: { active: string; children: ReactNode }) {
  return <SectionBoundary key={active}>
    <Suspense fallback={<PageSkeleton />}>
      <div className="tab-content min-w-0">{children}</div>
    </Suspense>
  </SectionBoundary>;
}
