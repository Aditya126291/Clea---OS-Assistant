import {
  ArrowLeft,
  ArrowUp,
  CheckCircle2,
  Folder,
  Loader2,
  Maximize2,
  Minimize2,
  PanelRight,
  Paperclip,
  ShieldAlert,
  ShieldQuestion,
  Square,
  Terminal,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import {
  memo,
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  canSteerHarnessRun,
  isExternalCliAdapter,
  isTerminalHarnessStatus,
  useHarnessCommandBuffer,
  useHarnessLatestCommandItemId,
  useHarnessPendingApprovals,
  useHarnessRun,
  useHarnessRunItemIds,
  useHarnessStore,
  type HarnessPendingApproval,
} from "@/protocol/harnessStore";
import type {
  ApprovalDecision,
  HarnessAdapterId,
  HarnessApprovalScope,
  HarnessAttachment,
  HarnessRunStatus,
} from "@/protocol/types";
import {
  formatAdapterLabel,
  pickAttachmentsForPrompt,
  readBrowserFilesToAttachments,
  workspaceBasename,
} from "./harnessHelpers";
import type { InspectorTab } from "./InspectorPanel";
import { TimelineItemRow } from "./TimelineItemRow";

interface CardStatusMeta {
  label: string;
  dotClass: string;
  textClass: string;
  barClass: string;
  kind: "working" | "waiting" | "done" | "error" | "muted";
}

function deriveCardStatus(
  status: HarnessRunStatus | undefined,
  adapter: HarnessAdapterId | undefined,
): CardStatusMeta {
  switch (status) {
    case "running":
      return {
        label: "Working",
        dotClass: "bg-[var(--accent)] animate-pulse",
        textClass: "text-[var(--accent)]",
        barClass: "bg-[var(--accent)]",
        kind: "working",
      };
    case "queued":
      return {
        label: "Thinking",
        dotClass: "bg-[var(--accent)] animate-pulse",
        textClass: "text-[var(--accent)]",
        barClass: "bg-[var(--accent)]",
        kind: "working",
      };
    case "awaiting_approval":
      return {
        label: "Needs your approval",
        dotClass: "bg-[var(--warning)]",
        textClass: "text-[var(--warning)]",
        barClass: "bg-[var(--warning)]",
        kind: "waiting",
      };
    case "awaiting_plan":
      return {
        label: "Plan ready",
        dotClass: "bg-[var(--accent)]",
        textClass: "text-[var(--accent)]",
        barClass: "bg-[var(--accent)]",
        kind: "waiting",
      };
    case "paused":
      return {
        label: "Paused (step limit)",
        dotClass: "bg-[var(--warning)]",
        textClass: "text-[var(--warning)]",
        barClass: "bg-[var(--warning)]",
        kind: "waiting",
      };
    case "succeeded":
      return isExternalCliAdapter(adapter)
        ? {
            label: "Done · Ready",
            dotClass: "bg-[var(--success)]",
            textClass: "text-[var(--success)]",
            barClass: "bg-[var(--success)]",
            kind: "done",
          }
        : {
            label: "Done",
            dotClass: "bg-[var(--success)]",
            textClass: "text-[var(--success)]",
            barClass: "bg-[var(--success)]",
            kind: "done",
          };
    case "failed":
      return {
        label: "Error",
        dotClass: "bg-[var(--danger)]",
        textClass: "text-[var(--danger)]",
        barClass: "bg-[var(--danger)]",
        kind: "error",
      };
    case "cancelled":
      return {
        label: "Cancelled",
        dotClass: "bg-[var(--text-subtle)]",
        textClass: "text-[var(--text-subtle)]",
        barClass: "bg-[var(--text-subtle)]",
        kind: "muted",
      };
    default:
      return {
        label: "Idle",
        dotClass: "bg-[var(--text-subtle)]",
        textClass: "text-[var(--text-muted)]",
        barClass: "bg-[var(--border-strong)]",
        kind: "muted",
      };
  }
}

const AgentLiveCommandSnippet = memo(function AgentLiveCommandSnippet({
  runId,
}: {
  runId: string;
}) {
  const latestItemId = useHarnessLatestCommandItemId(runId);
  const buffer = useHarnessCommandBuffer(latestItemId);

  if (!buffer || buffer.chunks.length === 0) return null;

  const tailChunks = buffer.chunks.slice(-40);

  return (
    <div
      data-testid={`agent-card-command-output-${runId}`}
      className="overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg)] text-[11px]"
    >
      <div className="flex items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-subtle)] px-3 py-1.5 text-[10px] text-[var(--text-subtle)]">
        <span className="flex items-center gap-1.5 font-mono">
          <Terminal className="h-3 w-3" aria-hidden="true" />
          <span>Live output</span>
        </span>
        {buffer.truncated && <span className="text-[var(--warning)]">trimmed</span>}
      </div>
      <pre className="m-0 max-h-36 overflow-auto whitespace-pre-wrap break-words px-3 py-2 font-mono text-[11px] leading-relaxed">
        {tailChunks.map((entry, idx) => (
          <span
            key={idx}
            className={cn(
              entry.stream === "stderr" ? "text-[var(--danger)]" : "text-[var(--text)]",
            )}
          >
            {entry.chunk}
          </span>
        ))}
      </pre>
    </div>
  );
});

const CardApprovalRow = memo(function CardApprovalRow({
  approval,
  hasWorkspace,
  onApprove,
}: {
  approval: HarnessPendingApproval;
  hasWorkspace: boolean;
  onApprove: (approvalId: string, decision: ApprovalDecision, scope: HarnessApprovalScope) => void;
}) {
  const [confirmingDestructive, setConfirmingDestructive] = useState(false);
  const isDestructive = approval.riskLevel === "destructive";
  const isSubmitting = approval.status === "submitting";

  const handleAllow = (scope: HarnessApprovalScope) => {
    if (isDestructive && !confirmingDestructive) {
      setConfirmingDestructive(true);
      return;
    }
    setConfirmingDestructive(false);
    onApprove(approval.approvalId, "allow", scope);
  };

  return (
    <div
      role="region"
      aria-label={`Approval required for ${approval.tool}`}
      data-testid={`agent-card-approval-${approval.approvalId}`}
      className={cn(
        "border-t px-4 py-3 text-xs",
        isDestructive
          ? "border-[var(--danger)]/35 bg-[var(--danger-soft)]"
          : "border-[var(--warning)]/35 bg-[var(--warning-soft)]",
      )}
    >
      <div className="flex items-start gap-2">
        {isDestructive ? (
          <ShieldAlert
            className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--danger)]"
            aria-hidden="true"
          />
        ) : (
          <ShieldQuestion
            className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warning)]"
            aria-hidden="true"
          />
        )}
        <div className="min-w-0 flex-1">
          <div className="font-medium text-[var(--text)]">
            Wants to run: <code className="font-mono text-[11px]">{approval.tool}</code>
          </div>
          {approval.reason && (
            <p className="mt-0.5 truncate text-[11px] text-[var(--text-muted)]">
              {approval.reason}
            </p>
          )}
        </div>
      </div>

      <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
        {isSubmitting ? (
          <span className="text-[11px] text-[var(--text-subtle)]">Sending…</span>
        ) : confirmingDestructive ? (
          <>
            <Button
              size="sm"
              variant="destructive"
              onClick={() => handleAllow("once")}
              className="h-7 rounded-lg px-3 text-xs"
            >
              Confirm Destructive
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setConfirmingDestructive(false)}
              className="h-7 rounded-lg px-2.5 text-xs"
            >
              Cancel
            </Button>
          </>
        ) : (
          <>
            <Button
              size="sm"
              variant={isDestructive ? "destructive" : "default"}
              onClick={() => handleAllow("once")}
              className="h-7 rounded-lg px-3 text-xs"
            >
              Allow once
            </Button>
            {!isDestructive && hasWorkspace && (
              <Button
                size="sm"
                variant="secondary"
                onClick={() => handleAllow("session_workspace")}
                className="h-7 rounded-lg px-2.5 text-xs"
              >
                Allow workspace
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              onClick={() => onApprove(approval.approvalId, "deny", "once")}
              className="h-7 rounded-lg px-2.5 text-xs"
            >
              Deny
            </Button>
          </>
        )}
      </div>
    </div>
  );
});

export interface AgentCardProps {
  runId: string;
  isFocused: boolean;
  onToggleFocus: (runId: string) => void;
  onInspect: (runId: string, tab?: InspectorTab, itemId?: string) => void;
}

export const AgentCard = memo(function AgentCard({
  runId,
  isFocused,
  onToggleFocus,
  onInspect,
}: AgentCardProps) {
  const run = useHarnessRun(runId);
  const itemIds = useHarnessRunItemIds(runId);
  const pendingApprovals = useHarnessPendingApprovals(runId);
  const steerStatus = useHarnessStore((s) => s.steerStatusByRun[runId]);
  const hasOlder = useHarnessStore((s) => Boolean(s.hasOlderByRun[runId]));
  const historyStatus = useHarnessStore((s) => s.historyStatusByRun[runId] ?? "idle");

  const ensureRunSnapshot = useHarnessStore((s) => s.ensureRunSnapshot);
  const loadOlderHistory = useHarnessStore((s) => s.loadOlderHistory);
  const cancelRun = useHarnessStore((s) => s.cancelRun);
  const deleteRun = useHarnessStore((s) => s.deleteRun);
  const steerRun = useHarnessStore((s) => s.steerRun);
  const approveRun = useHarnessStore((s) => s.approveRun);
  const setRunMode = useHarnessStore((s) => s.setRunMode);

  const [promptText, setPromptText] = useState("");
  const [attachments, setAttachments] = useState<HarnessAttachment[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    void ensureRunSnapshot(runId);
  }, [runId, ensureRunSnapshot]);

  const handleApprovePlan = useCallback(() => {
    void setRunMode(runId, { interaction_mode: "execute" });
  }, [runId, setRunMode]);

  const handleInspectDiff = useCallback(
    (itemId: string) => {
      onInspect(runId, "diff", itemId);
    },
    [runId, onInspect],
  );

  const handleSelectItem = useCallback(
    (itemId: string) => {
      onInspect(runId, undefined, itemId);
    },
    [runId, onInspect],
  );

  const handleApprove = useCallback(
    (approvalId: string, decision: ApprovalDecision, scope: HarnessApprovalScope) => {
      void approveRun(runId, approvalId, decision, scope);
    },
    [runId, approveRun],
  );

  if (!run) return null;

  const adapterLabel = formatAdapterLabel(run.adapter);
  const effectiveStatus: HarnessRunStatus | undefined =
    pendingApprovals.length > 0 ? "awaiting_approval" : run.status;
  const statusInfo = deriveCardStatus(effectiveStatus, run.adapter);
  const isTerminal = isTerminalHarnessStatus(run.status);
  const canSteer = canSteerHarnessRun(run);
  const folderName = workspaceBasename(run.workspace_path);
  const canApprovePlan = run.status === "awaiting_plan";
  const needsAttention = pendingApprovals.length > 0 || run.status === "awaiting_approval";

  const stepsTaken = run.steps_taken ?? 0;
  const maxSteps = run.max_steps ?? 0;
  const hasBoundedProgress = maxSteps > 0 && stepsTaken >= 0;
  const progressPct =
    statusInfo.kind === "done"
      ? 100
      : hasBoundedProgress
        ? Math.min(
            100,
            Math.max(stepsTaken > 0 ? 10 : 6, Math.round((stepsTaken / maxSteps) * 100)),
          )
        : statusInfo.kind === "working"
          ? 38
          : statusInfo.kind === "waiting"
            ? 55
            : statusInfo.kind === "error"
              ? 100
              : 0;
  const isIndeterminate = statusInfo.kind === "working" && !hasBoundedProgress;

  const stepSummary =
    statusInfo.kind === "working" && hasBoundedProgress
      ? ` · step ${stepsTaken} of ${maxSteps}`
      : statusInfo.kind === "working" && stepsTaken > 0
        ? ` · step ${stepsTaken}`
        : "";

  const handleAttachClick = async () => {
    const picked = await pickAttachmentsForPrompt();
    if (picked !== null) {
      if (picked.length > 0) {
        setAttachments((prev) => [...prev, ...picked]);
      }
      return;
    }
    fileInputRef.current?.click();
  };

  const handleFileChange = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) {
      const next = await readBrowserFilesToAttachments(files);
      setAttachments((prev) => [...prev, ...next]);
    }
    e.target.value = "";
  };

  const handleSubmit = async (e?: FormEvent) => {
    e?.preventDefault();
    const trimmed = promptText.trim();
    if (!canSteer || !trimmed || steerStatus?.pending) return;
    const ok = await steerRun(runId, trimmed, attachments.length > 0 ? attachments : undefined);
    if (ok) {
      setPromptText("");
      setAttachments([]);
    }
  };

  const handlePromptKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void handleSubmit();
    }
  };

  return (
    <article
      data-testid={`agent-card-${runId}`}
      aria-label={`Agent ${run.title || run.run_id}`}
      className={cn(
        "group flex min-h-0 flex-col overflow-hidden rounded-2xl border bg-[var(--surface)] transition-colors",
        needsAttention
          ? "border-[var(--warning)]/75 shadow-[0_0_0_1px_rgba(245,180,84,0.18)]"
          : isFocused
            ? "border-[var(--border-strong)]"
            : "border-[var(--border)] hover:border-[var(--border-strong)]",
      )}
    >
      {/* Calm Two-Line Card Header with Progress Bar */}
      <header className="shrink-0 space-y-2.5 border-b border-[var(--border)]/70 px-4 pt-3.5 pb-3">
        {isFocused && (
          <button
            type="button"
            onClick={() => onToggleFocus(runId)}
            className="inline-flex items-center gap-1 text-xs font-medium text-[var(--text-muted)] transition-colors hover:text-[var(--text)] cursor-pointer"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            <span>All agents</span>
          </button>
        )}

        <div className="flex items-center justify-between gap-2.5">
          <h3 className="min-w-0 truncate text-[14px] font-semibold tracking-tight text-[var(--text)]">
            {run.title || run.goal || run.run_id}
          </h3>

          <span className="shrink-0 rounded-full border border-[var(--border)] bg-[var(--bg-subtle)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--text-muted)]">
            {adapterLabel}
          </span>
        </div>

        {/* Status Line + Quiet Card Actions */}
        <div className="flex items-center justify-between gap-2 text-xs">
          <div className="flex min-w-0 items-center gap-1.5">
            {statusInfo.kind === "done" ? (
              <CheckCircle2
                className="h-3.5 w-3.5 shrink-0 text-[var(--success)]"
                aria-hidden="true"
              />
            ) : statusInfo.kind === "error" ? (
              <XCircle className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]" aria-hidden="true" />
            ) : (
              <span
                aria-hidden="true"
                className={cn("h-2 w-2 shrink-0 rounded-full", statusInfo.dotClass)}
              />
            )}
            <span
              data-testid={`agent-card-status-${runId}`}
              className={cn("truncate font-medium", statusInfo.textClass)}
            >
              {statusInfo.label}
            </span>
            {stepSummary && (
              <span className="shrink-0 text-[var(--text-subtle)]">{stepSummary}</span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {folderName && (
              <span
                title={run.workspace_path ?? undefined}
                className="hidden xl:inline-flex max-w-[100px] items-center gap-1 truncate pr-1 text-[11px] text-[var(--text-subtle)]"
              >
                <Folder className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span className="truncate">{folderName}</span>
              </span>
            )}
            <div className="flex items-center gap-0.5 opacity-60 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
              <Button
                size="icon"
                variant="ghost"
                onClick={() => onToggleFocus(runId)}
                aria-label={isFocused ? "Exit focus view" : "Focus agent"}
                title={isFocused ? "Back to grid" : "Focus agent"}
                className="h-6 w-6 rounded-lg text-[var(--text-muted)] hover:text-[var(--text)]"
              >
                {isFocused ? (
                  <Minimize2 className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <Maximize2 className="h-3.5 w-3.5" aria-hidden="true" />
                )}
              </Button>
              <Button
                size="icon"
                variant="ghost"
                onClick={() => onInspect(runId)}
                aria-label="Inspect agent"
                title="View changes and context"
                className="h-6 w-6 rounded-lg text-[var(--text-muted)] hover:text-[var(--text)]"
              >
                <PanelRight className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
              {!isTerminal && (
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={() => void cancelRun(runId)}
                  aria-label="Stop agent"
                  title="Stop agent"
                  className="h-6 w-6 rounded-lg text-[var(--text-muted)] hover:text-[var(--danger)]"
                >
                  <Square className="h-3 w-3 fill-current" aria-hidden="true" />
                </Button>
              )}
              <Button
                size="icon"
                variant="ghost"
                onClick={() => void deleteRun(runId)}
                aria-label="Remove agent"
                title={isTerminal ? "Remove agent" : "Stop and remove agent"}
                data-testid={`agent-card-remove-${runId}`}
                className="h-6 w-6 rounded-lg text-[var(--text-muted)] hover:text-[var(--danger)]"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>

        {/* Sleek Thin Progress Bar */}
        {statusInfo.kind !== "muted" && (
          <div
            aria-hidden="true"
            className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]"
          >
            {isIndeterminate ? (
              <div
                className={cn(
                  "clea-progress-indeterminate h-full w-2/5 rounded-full",
                  statusInfo.barClass,
                )}
              />
            ) : (
              <div
                className={cn(
                  "h-full rounded-full transition-all duration-300",
                  statusInfo.barClass,
                )}
                style={{ width: `${progressPct}%` }}
              />
            )}
          </div>
        )}
      </header>

      {/* Scrollable Steps / Stream */}
      <div
        data-testid={`agent-card-stream-${runId}`}
        className="min-h-0 flex-1 space-y-2 overflow-y-auto px-4 py-3"
      >
        {hasOlder && (
          <div className="flex justify-center pb-1">
            <Button
              size="sm"
              variant="ghost"
              disabled={historyStatus === "loading"}
              onClick={() => void loadOlderHistory(runId)}
              className="h-6.5 gap-1 rounded-lg px-2.5 text-[11px] text-[var(--text-subtle)]"
            >
              {historyStatus === "loading" && (
                <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
              )}
              <span>Load earlier steps</span>
            </Button>
          </div>
        )}

        {itemIds.length > 0 ? (
          itemIds.map((itemId) => (
            <TimelineItemRow
              key={itemId}
              itemId={itemId}
              canApprovePlan={canApprovePlan}
              onApprovePlan={handleApprovePlan}
              onSelectItem={handleSelectItem}
              onInspectDiff={handleInspectDiff}
            />
          ))
        ) : (
          <div className="rounded-xl border border-dashed border-[var(--border)] bg-[var(--bg)]/50 px-3.5 py-3 text-xs leading-relaxed text-[var(--text-muted)]">
            {run.summary || run.goal || (isTerminal ? "Finished." : "Starting task…")}
          </div>
        )}

        <AgentLiveCommandSnippet runId={runId} />

        {run.status === "succeeded" && (
          <div className="pt-1">
            <Button
              size="sm"
              variant="outline"
              onClick={() => onInspect(runId, "diff")}
              className="h-7.5 rounded-xl px-3 text-xs"
            >
              Review changes
            </Button>
          </div>
        )}

        {run.error && (
          <div
            role="alert"
            className="rounded-xl border border-red-500/35 bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]"
          >
            {run.error}
          </div>
        )}
      </div>

      {/* Inline Approval Bar */}
      {pendingApprovals.map((approval) => (
        <CardApprovalRow
          key={approval.approvalId}
          approval={approval}
          hasWorkspace={Boolean(run.workspace_path)}
          onApprove={handleApprove}
        />
      ))}

      {/* Bottom Per-Agent Follow-up Bar */}
      <div className="shrink-0 border-t border-[var(--border)]/70 bg-[var(--bg-subtle)]/40 px-3.5 py-2.5">
        {attachments.length > 0 && (
          <div className="mb-2 flex flex-wrap items-center gap-1">
            {attachments.map((att, idx) => (
              <span
                key={`${att.name}-${idx}`}
                className="inline-flex max-w-[160px] items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 text-[10px] text-[var(--text-muted)]"
              >
                <span className="truncate font-mono">{att.name}</span>
                <button
                  type="button"
                  aria-label={`Remove ${att.name}`}
                  onClick={() => setAttachments((prev) => prev.filter((_, i) => i !== idx))}
                  className="text-[var(--text-subtle)] hover:text-[var(--danger)] cursor-pointer"
                >
                  <X className="h-2.5 w-2.5" aria-hidden="true" />
                </button>
              </span>
            ))}
          </div>
        )}

        <form onSubmit={(e) => void handleSubmit(e)} className="flex items-center gap-1.5">
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => void handleFileChange(e)}
            aria-hidden="true"
            tabIndex={-1}
          />
          <Button
            size="icon"
            variant="ghost"
            disabled={!canSteer}
            onClick={() => void handleAttachClick()}
            aria-label={`Attach files to ${run.title || run.run_id}`}
            title="Attach files"
            className="h-7.5 w-7.5 shrink-0 rounded-xl text-[var(--text-muted)] hover:text-[var(--text)]"
          >
            <Paperclip className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
          <input
            type="text"
            value={promptText}
            onChange={(e) => setPromptText(e.target.value)}
            onKeyDown={handlePromptKeyDown}
            disabled={!canSteer || Boolean(steerStatus?.pending)}
            placeholder={
              canSteer
                ? run.status === "paused"
                  ? "Step limit reached — message to continue…"
                  : `Send a note to ${run.title || adapterLabel}…`
                : "Done — start a new task to continue"
            }
            aria-label={`Message ${run.title || run.run_id}`}
            className="h-7.5 min-w-0 flex-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] transition-colors focus:border-[var(--accent-border)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-45"
          />
          <Button
            type="submit"
            size="icon"
            variant={promptText.trim() && canSteer ? "default" : "secondary"}
            disabled={!canSteer || !promptText.trim() || Boolean(steerStatus?.pending)}
            aria-label={`Send prompt to ${run.title || run.run_id}`}
            className="h-7.5 w-7.5 shrink-0 rounded-xl"
          >
            <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </form>

        {steerStatus?.error && (
          <p role="alert" className="mt-1.5 text-[10px] text-[var(--danger)]">
            {steerStatus.error}
          </p>
        )}
      </div>
    </article>
  );
});
