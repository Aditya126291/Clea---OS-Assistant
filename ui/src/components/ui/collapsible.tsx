import { ChevronRight } from "lucide-react";
import { useState, type ReactNode } from "react";
import { cn } from "@/lib/utils";

export interface CollapsibleCardProps {
  title: ReactNode;
  badge?: ReactNode;
  meta?: ReactNode;
  defaultOpen?: boolean;
  children: ReactNode;
  className?: string;
}

export function CollapsibleCard({
  title,
  badge,
  meta,
  defaultOpen = false,
  children,
  className,
}: CollapsibleCardProps) {
  const [open, setOpen] = useState(defaultOpen);

  return (
    <div
      className={cn(
        "rounded-xl border border-[var(--border)] bg-[var(--surface)]/85 text-xs transition-colors hover:border-[var(--border-strong)]",
        className,
      )}
    >
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center justify-between gap-3 rounded-xl px-3.5 py-2 text-left transition-colors hover:bg-[var(--surface-elevated)]/60 cursor-pointer"
      >
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate font-medium text-[var(--text)]">{title}</span>
          {badge}
        </span>
        <span className="flex shrink-0 items-center gap-1.5 text-[11px] text-[var(--text-subtle)]">
          {meta && <span>{meta}</span>}
          <span className="hidden sm:inline text-[var(--text-muted)]">Details</span>
          <ChevronRight
            className={cn(
              "h-3.5 w-3.5 shrink-0 text-[var(--text-subtle)] transition-transform duration-150",
              open && "rotate-90",
            )}
            aria-hidden="true"
          />
        </span>
      </button>
      {open && (
        <div className="border-t border-[var(--border)] bg-[var(--bg-subtle)]/50 px-3.5 py-2.5 rounded-b-xl">
          {children}
        </div>
      )}
    </div>
  );
}
