import { ChevronRight } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { cn } from "@/lib/utils";
import { memoryType, memoryTypes, typeColor } from "./memoryTypes";

export function MemoryDistribution({ counts, threshold }: { counts: Record<string, number>; threshold: number }) {
  const { t } = useTranslation("memory");
  const types = [...memoryTypes.filter(key => key in counts), ...Object.keys(counts).filter(key => !memoryType(key))];
  const segments = types.map(key => {
    const type = memoryType(key);
    return { key, type, count: counts[key] ?? 0, color: type ? typeColor[type] : "bg-muted" };
  });

  if (!segments.length) return <p className="mb-4 text-sm text-muted">{t("noMemory")}</p>;
  return (
    <div className="mb-4 border-b border-border pb-4">
      <div aria-hidden className="mb-2 flex h-2.5 gap-0.5 overflow-hidden rounded-full bg-elevated">
        {segments.filter(item => item.count > 0).map(({ key, color, count }) => (
          <span key={key} style={{ flexGrow: count }} className={color} />
        ))}
      </div>
      <div className="grid grid-cols-2 gap-1 sm:grid-cols-3 lg:grid-cols-5">
        {segments.map(({ key, type, color, count }) => {
          const label = (
            <span className="flex min-w-0 flex-1 items-center gap-2 text-xs text-muted">
              <span aria-hidden className={cn("size-2 shrink-0 rounded-full", color)} />
              <span className="break-words">{type ? t(type) : key}</span>
              <strong className={cn("ml-auto text-lg font-semibold tabular-nums",
                count >= threshold ? "text-danger" : count >= threshold * 0.7 ? "text-warn" : "text-heading")}>{count}</strong>
            </span>
          );
          return type ? (
            <Link key={key} to={`?tab=ltm&memory_type=${type}`}
              className="group flex min-h-11 items-center gap-1 rounded-lg px-2 transition-colors hover:bg-hover focus-visible:bg-hover">
              {label}<ChevronRight aria-hidden size={14} className="shrink-0 text-muted group-hover:text-accent" />
            </Link>
          ) : <div key={key} className="flex min-h-11 px-2">{label}</div>;
        })}
      </div>
    </div>
  );
}
