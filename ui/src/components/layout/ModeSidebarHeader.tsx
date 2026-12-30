import { Command } from "lucide-react";
import type { ReactNode } from "react";
import { CleaAvatarImg } from "@/components/ui/clea-avatar-img";
import { cn } from "@/lib/utils";
import type { ConnectionState } from "@/protocol/types";

export interface ModeSidebarHeaderProps {
  mode: "chat" | "harness";
  connectionState: ConnectionState;
  onSelectMode: (mode: "chat" | "harness") => void;
  onOpenCommandPalette?: () => void;
  /** Number of Harness agents currently waiting for user approval (shown as subtle badge when in Chat mode). */
  harnessAttentionCount?: number;
  /** Optional custom avatar slot (used by Chat Sidebar to mount the inline animated SVG avatar). */
  avatarSlot?: ReactNode;
  avatarTestId?: string;
  navAriaLabel?: string;
}

export function ModeSidebarHeader({
  mode,
  connectionState,
  onSelectMode,
  onOpenCommandPalette,
  harnessAttentionCount = 0,
  avatarSlot,
  avatarTestId,
  navAriaLabel = "Mode switcher",
}: ModeSidebarHeaderProps) {
  const isConnected = connectionState === "connected";

  return (
    <div className="shrink-0">
      <div className="flex items-center justify-between px-4 pt-4 pb-3">
        <div className="flex min-w-0 items-center gap-2.5">
          {avatarSlot ?? (
            <CleaAvatarImg
              data-testid={avatarTestId}
              data-connection-state={connectionState}
              className={cn(
                "h-7 w-7 rounded-full overflow-hidden ring-[1.5px] transition-shadow",
                isConnected
                  ? "ring-[var(--accent)]/85 shadow-[0_0_12px_rgba(139,124,246,0.28)]"
                  : "ring-zinc-500/60 dark:ring-zinc-600",
              )}
            />
          )}
          <span className="truncate text-[15px] font-semibold tracking-tight text-[var(--text)]">
            Clea
          </span>
        </div>

        {onOpenCommandPalette && (
          <button
            type="button"
            onClick={onOpenCommandPalette}
            aria-label="Open command palette"
            title="Command Palette (Ctrl+K)"
            className="inline-flex h-7 items-center gap-1 rounded-lg border border-transparent px-2 text-[11px] font-medium text-[var(--text-subtle)] transition-colors hover:border-[var(--border)] hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
          >
            <Command className="h-3 w-3" aria-hidden="true" />
            <span>K</span>
          </button>
        )}
      </div>

      <nav aria-label={navAriaLabel} className="px-3 pb-3">
        <div className="grid grid-cols-2 gap-1 rounded-full border border-[var(--border)] bg-[var(--bg)] p-1">
          <button
            type="button"
            onClick={() => onSelectMode("chat")}
            aria-current={mode === "chat" ? "page" : undefined}
            className={cn(
              "flex items-center justify-center gap-1.5 rounded-full py-1.5 text-xs font-medium transition-all cursor-pointer",
              mode === "chat"
                ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                : "text-[var(--text-muted)] hover:text-[var(--text)]",
            )}
          >
            {mode === "chat" && (
              <span
                aria-hidden="true"
                className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--accent)]"
              />
            )}
            <span>Chat</span>
          </button>

          <button
            type="button"
            onClick={() => onSelectMode("harness")}
            aria-current={mode === "harness" ? "page" : undefined}
            className={cn(
              "flex items-center justify-center gap-1.5 rounded-full py-1.5 text-xs font-medium transition-all cursor-pointer",
              mode === "harness"
                ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                : "text-[var(--text-muted)] hover:text-[var(--text)]",
            )}
          >
            {mode === "harness" && (
              <span
                aria-hidden="true"
                className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--accent)]"
              />
            )}
            <span>Harness</span>
            {mode !== "harness" && harnessAttentionCount > 0 && (
              <span
                data-testid="harness-attention-badge"
                title={`${harnessAttentionCount} agent${harnessAttentionCount === 1 ? "" : "s"} waiting for you`}
                className="inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-[var(--warning-soft)] px-1 text-[10px] font-semibold text-[var(--warning)]"
              >
                {harnessAttentionCount}
              </span>
            )}
          </button>
        </div>
      </nav>
    </div>
  );
}
