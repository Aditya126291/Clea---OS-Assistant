import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  Clock,
  FileText,
  GitBranch,
  Loader2,
  PauseCircle,
  Plus,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { memo, useCallback } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  isTerminalHarnessStatus,
  useHarnessActiveRunId,
  useHarnessRunOrder,
  useHarnessStore,
} from "@/protocol/harnessStore";
import type { HarnessRunStatus } from "@/protocol/types";

interface RunRowProps {
  runId: string;
  isSelected: boolean;
  onSelect: (runId: string) => void;
}

function renderStatusIcon(
  status: HarnessRunStatus | undefined,
  goalVerified: boolean | null | undefined,
) {
  switch (status) {
    case "running":
      return (
        <Loader2
          className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--ring)]"
          aria-hidden="true"
        />
      );
    case "queued":
      return (
        <Clock className="h-3.5 w-3.5 shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
      );
    case "awaiting_approval":
      return (
        <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-[var(--warning)]" aria-hidden="true" />
      );
    case "awaiting_plan":
      return <FileText className="h-3.5 w-3.5 shrink-0 text-[var(--ring)]" aria-hidden="true" />;
    case "paused":
      return (
        <PauseCircle className="h-3.5 w-3.5 shrink-0 text-[var(--warning)]" aria-hidden="true" />
      );
    case "succeeded":
      return goalVerified === false ? (
        <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[var(--warning)]" aria-hidden="true" />
      ) : (
        <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[var(--success)]" aria-hidden="true" />
      );
    case "failed":
      return <XCircle className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]" aria-hidden="true" />;
    case "cancelled":
      return <Ban className="h-3.5 w-3.5 shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />;
    default:
      return (
        <Clock className="h-3.5 w-3.5 shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
      );
  }
}

function statusLabel(status: HarnessRunStatus | undefined): string {
  switch (status) {
    case "awaiting_approval":
      return "approval";
    case "awaiting_plan":
      return "plan";
    case "paused":
      return "Paused";
    default:
      return status ?? "queued";
  }
}

const RunListRow = memo(function RunListRow({ runId, isSelected, onSelect }: RunRowProps) {
  const run = useHarnessStore((s) => s.runsById[runId]);
  const pendingApprovalCount = useHarnessStore((s) => s.pendingApprovalsByRun[runId]?.length ?? 0);

  if (!run) return null;

  const stepsTaken = run.steps_taken ?? 0;
  const maxSteps = run.max_steps ?? 35;
  const isTerminal = isTerminalHarnessStatus(run.status);

  return (
    <button
      type="button"
      onClick={() => onSelect(runId)}
      aria-current={isSelected ? "true" : undefined}
      data-testid={`harness-run-row-${runId}`}
      className={cn(
        "group flex w-full flex-col gap-1 rounded-lg border px-2.5 py-2 text-left transition-colors cursor-pointer",
        isSelected
          ? "border-[var(--border-strong)] bg-[var(--surface)] text-[var(--text)] shadow-xs"
          : "border-transparent bg-transparent text-[var(--text-muted)] hover:border-[var(--border)] hover:bg-[var(--surface)]/70 hover:text-[var(--text)]",
      )}
    >
      <div className="flex items-start justify-between gap-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          {renderStatusIcon(run.status, run.goal_verified)}
          <span className="truncate text-xs font-medium text-[var(--text)]">
            {run.title || run.goal || run.run_id}
          </span>
        </div>
        {run.goal_verified === true ? (
          <span title="Goal verified" aria-label="Goal verified" className="shrink-0">
            <ShieldCheck className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" />
          </span>
        ) : isTerminal && run.goal_verified === false ? (
          <span title="Goal unverified" aria-label="Goal unverified" className="shrink-0">
            <AlertTriangle className="h-3.5 w-3.5 text-[var(--warning)]" aria-hidden="true" />
          </span>
        ) : null}
      </div>

      <div className="flex flex-wrap items-center gap-1.5 pl-5 text-[10px] text-[var(--text-subtle)]">
        <span className="capitalize">{statusLabel(run.status)}</span>
        <span aria-hidden="true">·</span>
        <span className="font-mono">
          {maxSteps === 0 ? `${stepsTaken} steps` : `${stepsTaken}/${maxSteps} steps`}
        </span>
        {run.branch_name && (
          <span className="inline-flex max-w-[110px] items-center gap-0.5 truncate rounded bg-[var(--bg-subtle)] px-1 py-0.5 font-mono text-[10px] text-[var(--text-muted)] border border-[var(--border)]">
            <GitBranch className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
            <span className="truncate">{run.branch_name}</span>
          </span>
        )}
        {pendingApprovalCount > 0 && (
          <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
            {pendingApprovalCount} pending
          </Badge>
        )}
      </div>
    </button>
  );
});

export interface RunsSidebarProps {
  onSelectRun: (runId: string) => void;
  onNewRun: () => void;
}

export function RunsSidebar({ onSelectRun, onNewRun }: RunsSidebarProps) {
  const runOrder = useHarnessRunOrder();
  const runsById = useHarnessStore((s) => s.runsById);
  const activeRunId = useHarnessActiveRunId();
  const shellLoading = useHarnessStore((s) => s.shellLoading);
  const shellError = useHarnessStore((s) => s.shellError);
  const loadShellSnapshot = useHarnessStore((s) => s.loadShellSnapshot);

  const handleRefresh = useCallback(() => {
    void loadShellSnapshot();
  }, [loadShellSnapshot]);

  const activeIds: string[] = [];
  const recentIds: string[] = [];
  for (const id of runOrder) {
    const run = runsById[id];
    if (!run) continue;
    if (isTerminalHarnessStatus(run.status)) {
      recentIds.push(id);
    } else {
      activeIds.push(id);
    }
  }

  return (
    <aside
      aria-label="Harness runs"
      data-testid="harness-runs-sidebar"
      className="flex h-full w-60 shrink-0 flex-col border-r border-[var(--border)] bg-[var(--bg-subtle)]"
    >
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] px-3 py-2.5">
        <div className="min-w-0">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
            Runs
          </h2>
        </div>
        <div className="flex items-center gap-1">
          <Button
            size="icon"
            variant="ghost"
            onClick={handleRefresh}
            aria-label="Refresh runs"
            title="Refresh runs"
            className="h-7 w-7"
          >
            <RefreshCw
              className={cn("h-3.5 w-3.5", shellLoading && "animate-spin")}
              aria-hidden="true"
            />
          </Button>
          <Button size="sm" variant="default" onClick={onNewRun} className="h-7 gap-1 px-2 text-xs">
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            New Run
          </Button>
        </div>
      </div>

      {shellError && (
        <div
          role="alert"
          className="mx-2.5 mt-2 rounded-md border border-red-500/35 bg-red-500/10 px-2.5 py-1.5 text-[11px] text-[var(--danger)]"
        >
          {shellError}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto px-2 py-2 space-y-3">
        {activeIds.length === 0 && recentIds.length === 0 ? (
          <div className="px-2 py-6 text-center">
            <p className="text-xs font-medium text-[var(--text-muted)]">No harness runs yet</p>
            <p className="mt-1 text-[11px] text-[var(--text-subtle)]">
              Click New Run to start a structured desktop, browser, or code task.
            </p>
          </div>
        ) : (
          <>
            {activeIds.length > 0 && (
              <div className="space-y-1">
                <div className="flex items-center justify-between px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
                  <span>Active</span>
                  <span className="font-mono">{activeIds.length}</span>
                </div>
                {activeIds.map((runId) => (
                  <RunListRow
                    key={runId}
                    runId={runId}
                    isSelected={activeRunId === runId}
                    onSelect={onSelectRun}
                  />
                ))}
              </div>
            )}

            {recentIds.length > 0 && (
              <div className="space-y-1">
                <div className="flex items-center justify-between px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
                  <span>Recent</span>
                  <span className="font-mono">{recentIds.length}</span>
                </div>
                {recentIds.map((runId) => (
                  <RunListRow
                    key={runId}
                    runId={runId}
                    isSelected={activeRunId === runId}
                    onSelect={onSelectRun}
                  />
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
