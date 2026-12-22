import type { ReactNode } from "react";
import { TriangleAlert } from "lucide-react";
import { Button } from "@/components/ui/Button";

interface ReviewProps {
  message: string;
  content: string;
  children?: ReactNode;
  label: string;
  disabled?: boolean;
  onAccept: () => void;
}

export function RevisionReview({ message, content, children, label, disabled, onAccept }: ReviewProps) {
  return <section className="min-w-0 space-y-2 rounded-lg border border-warn/40 bg-card p-3 text-sm">
    <p role="alert" className="flex items-start gap-2 text-warn">
      <TriangleAlert size={16} aria-hidden className="mt-0.5 shrink-0" />
      {message}
    </p>
    {children}
    <p className="max-h-40 overflow-y-auto whitespace-pre-wrap [overflow-wrap:anywhere]">{content}</p>
    <Button size="sm" disabled={disabled} className="h-auto min-h-8 max-w-full whitespace-normal"
      onClick={onAccept}>{label}</Button>
  </section>;
}
