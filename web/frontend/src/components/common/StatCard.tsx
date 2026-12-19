import { cn } from "@/lib/utils";
import type { ReactNode } from "react";

interface StatCardProps {
  label: string;
  value: ReactNode;
  variant?: "default" | "ok" | "warn" | "danger";
  className?: string;
  compact?: boolean;
}

export function StatCard({ label, value, variant = "default", className, compact }: StatCardProps) {
  return (
    <div
      className={cn(
        "min-w-0",
        !compact && "rounded-xl border border-border bg-card p-4 sm:p-5",
        className,
      )}
    >
      <div className={cn("font-medium text-muted", compact ? "text-xs" : "text-[11px] uppercase tracking-wider")}>
        {label}
      </div>
      <div
        className={cn(
          "font-semibold leading-snug tabular-nums break-words",
          compact ? "mt-1 text-sm" : "mt-2 text-xl tracking-tight sm:text-2xl",
          variant === "ok" && "text-ok",
          variant === "warn" && "text-warn",
          variant === "danger" && "text-danger",
          variant === "default" && "text-heading",
        )}
      >
        {value}
      </div>
    </div>
  );
}
