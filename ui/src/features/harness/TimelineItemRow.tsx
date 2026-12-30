import {
  AlertTriangle,
  AppWindow,
  Brain,
  CheckCircle2,
  ChevronRight,
  Clock,
  Compass,
  Crosshair,
  FileDiff,
  Flag,
  GitCommitHorizontal,
  Globe,
  Layers,
  ListChecks,
  Loader2,
  Play,
  ShieldAlert,
  ShieldCheck,
  Target,
  Terminal,
  Wrench,
  XCircle,
} from "lucide-react";
import { memo, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useHarnessStore } from "@/protocol/harnessStore";
import type { HarnessItemKind, HarnessTimelineItem } from "@/protocol/types";

export interface TimelineItemRowProps {
  itemId: string;
  isSelected?: boolean;
  canApprovePlan?: boolean;
  onSelectItem?: (itemId: string) => void;
  onApprovePlan?: () => void;
  onOpenCommandOutput?: (itemId: string) => void;
  onInspectDiff?: (itemId: string) => void;
}

type DisplayKind = HarnessItemKind | "step_fold";

function kindMeta(kind: DisplayKind): {
  label: string;
  icon: typeof Wrench;
  accentClass: string;
} {
  switch (kind) {
    case "user_goal":
      return { label: "Goal", icon: Target, accentClass: "text-[var(--text)]" };
    case "plan":
      return { label: "Plan", icon: ListChecks, accentClass: "text-[var(--ring)]" };
    case "reasoning":
      return { label: "Reasoning", icon: Brain, accentClass: "text-[var(--text-muted)]" };
    case "browser_action":
      return { label: "Browser", icon: Globe, accentClass: "text-[var(--ring)]" };
    case "uia_action":
      return { label: "UIA", icon: AppWindow, accentClass: "text-[var(--text-muted)]" };
    case "visual_ground":
      return { label: "Visual Ground", icon: Crosshair, accentClass: "text-[var(--warning)]" };
    case "verification":
      return { label: "Verification", icon: ShieldCheck, accentClass: "text-[var(--success)]" };
    case "approval":
      return { label: "Approval", icon: ShieldAlert, accentClass: "text-[var(--warning)]" };
    case "command":
      return { label: "Command", icon: Terminal, accentClass: "text-[var(--text-muted)]" };
    case "file_diff":
      return { label: "File Diff", icon: FileDiff, accentClass: "text-[var(--ring)]" };
    case "checkpoint":
      return {
        label: "Checkpoint",
        icon: GitCommitHorizontal,
        accentClass: "text-[var(--text-muted)]",
      };
    case "step_fold":
      return { label: "Folded Steps", icon: Layers, accentClass: "text-[var(--text-subtle)]" };
    case "compaction":
      return { label: "Compaction", icon: Layers, accentClass: "text-[var(--text-subtle)]" };
    case "steering":
      return { label: "Steer", icon: Compass, accentClass: "text-[var(--ring)]" };
    case "summary":
      return { label: "Summary", icon: Flag, accentClass: "text-[var(--text)]" };
    case "tool_call":
    default:
      return { label: "Tool", icon: Wrench, accentClass: "text-[var(--text-muted)]" };
  }
}

function renderStatusDot(status: string | undefined) {
  if (status === "running" || status === "streaming" || status === "in_progress") {
    return (
      <Loader2 className="h-3 w-3 shrink-0 animate-spin text-[var(--ring)]" aria-hidden="true" />
    );
  }
  if (status === "pending" || status === "proposed") {
    return <Clock className="h-3 w-3 shrink-0 text-[var(--warning)]" aria-hidden="true" />;
  }
  if (status === "error" || status === "failed" || status === "denied") {
    return <XCircle className="h-3 w-3 shrink-0 text-[var(--danger)]" aria-hidden="true" />;
  }
  if (
    status === "completed" ||
    status === "succeeded" ||
    status === "allowed" ||
    status === "approved"
  ) {
    return <CheckCircle2 className="h-3 w-3 shrink-0 text-[var(--success)]" aria-hidden="true" />;
  }
  return null;
}

function hasPayloadDetails(item: HarnessTimelineItem): boolean {
  const hasArgs = Boolean(item.arguments && Object.keys(item.arguments).length > 0);
  const rawResult: unknown = item.result;
  const hasRes =
    rawResult !== undefined &&
    rawResult !== null &&
    (typeof rawResult === "string"
      ? rawResult.length > 0
      : typeof rawResult === "object"
        ? Object.keys(rawResult as Record<string, unknown>).length > 0
        : true);
  return hasArgs || hasRes;
}

function formatJsonPreview(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function extractRefBadge(item: HarnessTimelineItem): string | null {
  if (item.arguments && typeof item.arguments.ref === "string" && item.arguments.ref) {
    return item.arguments.ref;
  }
  if (
    item.result &&
    typeof item.result === "object" &&
    typeof (item.result as Record<string, unknown>).ref === "string" &&
    (item.result as Record<string, unknown>).ref
  ) {
    return String((item.result as Record<string, unknown>).ref);
  }
  if (item.tier) return item.tier;
  return null;
}

export const TimelineItemRow = memo(function TimelineItemRow({
  itemId,
  isSelected = false,
  canApprovePlan = false,
  onSelectItem,
  onApprovePlan,
  onOpenCommandOutput,
  onInspectDiff,
}: TimelineItemRowProps) {
  // Strict atomic subscription: streaming into item N re-renders ONLY TimelineItemRow(N).
  const item = useHarnessStore((s) => s.itemsById[itemId]);
  const [expanded, setExpanded] = useState(false);

  if (!item) return null;

  const displayKind = item.kind as DisplayKind;
  const { label, icon: Icon, accentClass } = kindMeta(displayKind);
  const detailsAvailable = hasPayloadDetails(item);
  const refBadge = extractRefBadge(item);
  const isRunning = item.status === "running" || item.status === "streaming";

  if (displayKind === "user_goal") {
    return (
      <article
        data-testid={`timeline-item-${item.item_id}`}
        data-item-kind="user_goal"
        className="rounded-xl border border-[var(--border-strong)] border-l-[3px] border-l-[var(--accent)] bg-[var(--surface)] p-3.5 shadow-xs"
      >
        <div className="flex items-center gap-2 text-[11px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
          <Target className="h-3.5 w-3.5 text-[var(--text)]" aria-hidden="true" />
          <span>Run Goal</span>
          {item.seq ? <span className="ml-auto font-mono text-[10px]">#{item.seq}</span> : null}
        </div>
        <p className="mt-1.5 whitespace-pre-wrap break-words text-sm font-medium text-[var(--text)]">
          {item.text || item.title}
        </p>
      </article>
    );
  }

  if (displayKind === "compaction" || displayKind === "step_fold") {
    return (
      <article
        data-testid={`timeline-item-${item.item_id}`}
        data-item-kind={displayKind}
        className="rounded-lg border border-dashed border-[var(--border)] bg-[var(--bg-subtle)]/70 px-3 py-2 text-xs"
      >
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
          className="flex w-full items-center justify-between gap-2 text-left text-[var(--text-subtle)] hover:text-[var(--text)] cursor-pointer"
        >
          <span className="flex min-w-0 items-center gap-2">
            <ChevronRight
              className={cn("h-3.5 w-3.5 shrink-0 transition-transform", expanded && "rotate-90")}
              aria-hidden="true"
            />
            <Layers className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="truncate font-medium">
              {item.title ||
                (displayKind === "step_fold" ? "Completed earlier steps" : "Context compacted")}
            </span>
          </span>
          <Badge variant="neutral" className="shrink-0">
            {label}
          </Badge>
        </button>
        {expanded && (item.text || (item.result !== undefined && item.result !== null)) && (
          <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded border border-[var(--border)] bg-[var(--surface)] p-2 font-mono text-[11px] text-[var(--text-muted)]">
            {item.text || formatJsonPreview(item.result)}
          </pre>
        )}
      </article>
    );
  }

  if (displayKind === "plan") {
    return (
      <article
        data-testid={`timeline-item-${item.item_id}`}
        data-item-kind="plan"
        className={cn(
          "rounded-xl border bg-[var(--surface)] p-3.5 text-xs",
          isSelected ? "border-[var(--ring)]" : "border-[var(--border-strong)]",
        )}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <ListChecks className="h-4 w-4 text-[var(--ring)]" aria-hidden="true" />
            <span className="font-semibold text-[var(--text)]">
              {item.title || "Proposed Execution Plan"}
            </span>
            <Badge variant={canApprovePlan ? "warning" : "neutral"}>
              {canApprovePlan ? "Awaiting approval" : "Plan"}
            </Badge>
          </div>
          {canApprovePlan && onApprovePlan && (
            <Button
              size="sm"
              variant="default"
              onClick={onApprovePlan}
              className="h-7 gap-1.5 text-xs"
            >
              <Play className="h-3 w-3" aria-hidden="true" />
              Approve &amp; Execute
            </Button>
          )}
        </div>
        {item.text && (
          <div className="mt-2 whitespace-pre-wrap break-words rounded-md border border-[var(--border)] bg-[var(--bg-subtle)] p-2.5 font-mono text-[11px] text-[var(--text)]">
            {item.text}
            {isRunning && (
              <span
                className="ml-1 inline-block h-3 w-1.5 animate-pulse bg-[var(--ring)] align-middle"
                aria-hidden="true"
              />
            )}
          </div>
        )}
      </article>
    );
  }

  if (displayKind === "verification" || displayKind === "summary") {
    const verified = item.goal_verified;
    return (
      <article
        data-testid={`timeline-item-${item.item_id}`}
        data-item-kind={displayKind}
        className={cn(
          "rounded-xl border p-3.5 text-xs",
          verified === true
            ? "border-teal-500/35 bg-[var(--success-soft)]"
            : verified === false
              ? "border-amber-500/40 bg-[var(--warning-soft)]"
              : "border-[var(--border-strong)] bg-[var(--surface)]",
        )}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            {verified === true ? (
              <ShieldCheck className="h-4 w-4 text-[var(--success)]" aria-hidden="true" />
            ) : verified === false ? (
              <AlertTriangle className="h-4 w-4 text-[var(--warning)]" aria-hidden="true" />
            ) : (
              <Icon className={cn("h-4 w-4", accentClass)} aria-hidden="true" />
            )}
            <span className="font-semibold text-[var(--text)]">
              {item.title || (displayKind === "summary" ? "Run Summary" : "Verification Check")}
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            {verified === true && <Badge variant="success">Verified</Badge>}
            {verified === false && <Badge variant="warning">Unverified</Badge>}
            {item.verification_scope && (
              <Badge variant="neutral" className="font-mono">
                {item.verification_scope}
              </Badge>
            )}
          </div>
        </div>
        {item.text && (
          <p className="mt-2 whitespace-pre-wrap break-words text-xs leading-relaxed text-[var(--text)]">
            {item.text}
            {isRunning && (
              <span
                className="ml-1 inline-block h-3 w-1.5 animate-pulse bg-[var(--text-muted)] align-middle"
                aria-hidden="true"
              />
            )}
          </p>
        )}
      </article>
    );
  }

  return (
    <article
      data-testid={`timeline-item-${item.item_id}`}
      data-item-kind={displayKind}
      className={cn(
        "rounded-xl border bg-[var(--bg)]/45 text-xs transition-colors",
        displayKind === "steering" && "border-l-[3px] border-l-[var(--accent)]",
        displayKind === "approval" && "border-l-[3px] border-l-[var(--warning)]",
        isSelected
          ? "border-[var(--accent-border)] bg-[var(--accent-soft)]/50"
          : "border-[var(--border)]/65 hover:border-[var(--border-strong)]",
      )}
    >
      <div className="flex items-center justify-between gap-2 px-3 py-2">
        <button
          type="button"
          aria-expanded={detailsAvailable ? expanded : undefined}
          onClick={() => {
            if (detailsAvailable) setExpanded((prev) => !prev);
            onSelectItem?.(item.item_id);
          }}
          className="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
        >
          {detailsAvailable ? (
            <ChevronRight
              className={cn(
                "h-3.5 w-3.5 shrink-0 text-[var(--text-subtle)] transition-transform",
                expanded && "rotate-90",
              )}
              aria-hidden="true"
            />
          ) : (
            <span className="w-3.5 shrink-0" aria-hidden="true" />
          )}
          {renderStatusDot(item.status)}
          <Icon className={cn("h-3.5 w-3.5 shrink-0", accentClass)} aria-hidden="true" />
          <span className="truncate font-medium text-[var(--text)]">
            {item.title || item.tool || label}
          </span>
          <span className="shrink-0 text-[10px] font-medium text-[var(--text-subtle)]">
            {label}
          </span>
          {refBadge && (
            <Badge variant="neutral" className="shrink-0 font-mono">
              {refBadge}
            </Badge>
          )}
          {item.risk_level && (
            <Badge
              variant={
                item.risk_level === "destructive"
                  ? "danger"
                  : item.risk_level === "reversible"
                    ? "warning"
                    : "neutral"
              }
              className="shrink-0"
            >
              {item.risk_level}
            </Badge>
          )}
          {item.decision && (
            <Badge variant={item.decision === "allow" ? "success" : "danger"} className="shrink-0">
              {item.decision}
              {item.scope ? ` · ${item.scope}` : ""}
            </Badge>
          )}
        </button>

        <div className="flex shrink-0 items-center gap-1.5">
          {item.goal_verified === true && (
            <Badge variant="success" className="px-1.5 py-0 text-[10px]">
              verified
            </Badge>
          )}
          {item.goal_verified === false && (
            <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
              unverified
            </Badge>
          )}
          {item.duration_ms !== undefined && item.duration_ms !== null && (
            <span className="font-mono text-[10px] text-[var(--text-subtle)]">
              {item.duration_ms}ms
            </span>
          )}
          {displayKind === "command" && onOpenCommandOutput && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => onOpenCommandOutput(item.item_id)}
              className="h-6 px-1.5 text-[11px]"
            >
              Output
            </Button>
          )}
          {displayKind === "file_diff" && onInspectDiff && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => onInspectDiff(item.item_id)}
              className="h-6 px-1.5 text-[11px]"
            >
              Diff
            </Button>
          )}
        </div>
      </div>

      {item.text && (
        <div
          className={cn(
            "px-3 pb-2.5 pl-9 whitespace-pre-wrap break-words",
            displayKind === "reasoning"
              ? "italic text-[var(--text-muted)]"
              : "text-[var(--text-muted)]",
          )}
        >
          {item.text}
          {isRunning && (
            <span
              className="ml-1 inline-block h-3 w-1.5 animate-pulse bg-[var(--ring)] align-middle"
              aria-hidden="true"
            />
          )}
        </div>
      )}

      {expanded && detailsAvailable && (
        <div className="space-y-2 border-t border-[var(--border)] bg-[var(--bg-subtle)]/50 px-3 py-2.5">
          {item.arguments && Object.keys(item.arguments).length > 0 && (
            <div>
              <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
                Arguments
              </div>
              <pre className="max-h-40 overflow-auto rounded border border-[var(--border)] bg-[var(--surface)] p-2 font-mono text-[11px] text-[var(--text-muted)]">
                {formatJsonPreview(item.arguments)}
              </pre>
            </div>
          )}
          {item.result !== undefined && item.result !== null && (
            <div>
              <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
                Result
              </div>
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded border border-[var(--border)] bg-[var(--surface)] p-2 font-mono text-[11px] text-[var(--text)]">
                {formatJsonPreview(item.result)}
              </pre>
            </div>
          )}
        </div>
      )}
    </article>
  );
});
