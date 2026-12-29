import {
  ArrowUp,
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

function deriveCardStatus(
  status: HarnessRunStatus | undefined,
  adapter: HarnessAdapterId | undefined,
): { label: string; dotClass: string } {
  switch (status) {
    case "running":
      return { label: "Active", dotClass: "bg-[var(--ring)] animate-pulse" };
    case "queued":
      return { label: "Thinking", dotClass: "bg-[var(--text-subtle)] animate-pulse" };
    case "awaiting_approval":
      return { label: "Needs Approval", dotClass: "bg-[var(--warning)]" };
    case "awaiting_plan":
      return { label: "Plan", dotClass: "bg-[var(--ring)]" };
    case "paused":
      return { label: "Paused (step limit)", dotClass: "bg-[var(--warning)]" };
    case "succeeded":
      return isExternalCliAdapter(adapter)
        ? { label: "Idle", dotClass: "bg-[var(--success)]" }
        : { label: "Completed", dotClass: "bg-[var(--success)]" };
    case "failed":
      return { label: "Error", dotClass: "bg-[var(--danger)]" };
    case "cancelled":
      return { label: "Cancelled", dotClass: "bg-[var(--text-subtle)]" };
    default:
      return { label: "Idle", dotClass: "bg-[var(--text-subtle)]" };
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
      className="rounded-md border border-[var(--border)] bg-[var(--bg)] text-[11px]"
    >
      <div className="flex items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-subtle)] px-2.5 py-1 text-[10px] text-[var(--text-subtle)]">
        <span className="flex items-center gap-1.5 font-mono">
          <Terminal className="h-3 w-3" aria-hidden="true" />
          <span>Live output</span>
        </span>
        {buffer.truncated && <span className="text-[var(--warning)]">trimmed</span>}
      </div>
      <pre className="m-0 max-h-36 overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-[11px] leading-relaxed">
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
        "border-t px-3 py-2 text-xs",
        isDestructive ? "border-red-500/35 bg-red-500/5" : "border-amber-500/35 bg-amber-500/5",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          {isDestructive ? (
            <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]" aria-hidden="true" />
          ) : (
            <ShieldQuestion
              className="h-3.5 w-3.5 shrink-0 text-[var(--warning)]"
              aria-hidden="true"
            />
          )}
          <span className="truncate font-medium text-[var(--text)]">
            Approve <code className="font-mono">{approval.tool}</code>
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          {isSubmitting ? (
            <span className="text-[11px] text-[var(--text-subtle)]">Sending…</span>
          ) : confirmingDestructive ? (
            <>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setConfirmingDestructive(false)}
                className="h-6 px-2 text-[11px]"
              >
                Cancel
              </Button>
              <Button
                size="sm"
                variant="destructive"
                onClick={() => handleAllow("once")}
                className="h-6 px-2 text-[11px]"
              >
                Confirm Destructive
              </Button>
            </>
          ) : (
            <>
              <Button
                size="sm"
                variant="outline"
                onClick={() => onApprove(approval.approvalId, "deny", "once")}
                className="h-6 px-2 text-[11px]"
              >
                Deny
              </Button>
              {!isDestructive && hasWorkspace && (
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => handleAllow("session_workspace")}
                  className="h-6 px-2 text-[11px]"
                >
                  Allow workspace
                </Button>
              )}
              <Button
                size="sm"
                variant={isDestructive ? "destructive" : "default"}
                onClick={() => handleAllow("once")}
                className="h-6 px-2 text-[11px]"
              >
                Allow once
              </Button>
            </>
          )}
        </div>
      </div>
      {approval.reason && (
        <p className="mt-1 truncate text-[11px] text-[var(--text-muted)]">{approval.reason}</p>
      )}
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
  const statusInfo = deriveCardStatus(run.status, run.adapter);
  const isTerminal = isTerminalHarnessStatus(run.status);
  const canSteer = canSteerHarnessRun(run);
  const folderName = workspaceBasename(run.workspace_path);
  const canApprovePlan = run.status === "awaiting_plan";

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
        "flex min-h-0 flex-col overflow-hidden rounded-lg border bg-[var(--surface)]",
        pendingApprovals.length > 0
          ? "border-amber-500/45"
          : isFocused
            ? "border-[var(--border-strong)]"
            : "border-[var(--border)]",
      )}
    >
      {/* Card Header */}
      <header className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--surface-elevated)] px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <span
            aria-hidden="true"
            className={cn("h-2 w-2 shrink-0 rounded-full", statusInfo.dotClass)}
          />
          <h3 className="truncate text-xs font-semibold text-[var(--text)]">
            {run.title || run.goal || run.run_id}
          </h3>
          <span className="shrink-0 rounded border border-[var(--border)] bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-muted)]">
            {adapterLabel}
          </span>
          <span
            data-testid={`agent-card-status-${runId}`}
            className={cn(
              "shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium",
              run.status === "cancelled"
                ? "border border-[var(--border)] bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                : "text-[var(--text-subtle)]",
            )}
          >
            {statusInfo.label}
          </span>
          {folderName && (
            <span
              title={run.workspace_path ?? undefined}
              className="hidden xl:inline-flex max-w-[110px] items-center gap-1 truncate rounded border border-[var(--border)] bg-[var(--bg)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-subtle)]"
            >
              <Folder className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{folderName}</span>
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <Button
            size="icon"
            variant="ghost"
            onClick={() => onToggleFocus(runId)}
            aria-label={isFocused ? "Exit focus view" : "Focus agent"}
            title={isFocused ? "Back to grid" : "Focus agent"}
            className="h-6 w-6 text-[var(--text-muted)] hover:text-[var(--text)]"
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
            title="Inspect diffs, refs, and context"
            className="h-6 w-6 text-[var(--text-muted)] hover:text-[var(--text)]"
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
              className="h-6 w-6 text-[var(--text-muted)] hover:text-[var(--danger)]"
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
            className="h-6 w-6 text-[var(--text-muted)] hover:text-[var(--danger)]"
          >
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      </header>

      {/* Internal Scrollable Message / Timeline Stream */}
      <div
        data-testid={`agent-card-stream-${runId}`}
        className="min-h-0 flex-1 space-y-2 overflow-y-auto px-3 py-2.5"
      >
        {hasOlder && (
          <div className="flex justify-center pb-1">
            <Button
              size="sm"
              variant="ghost"
              disabled={historyStatus === "loading"}
              onClick={() => void loadOlderHistory(runId)}
              className="h-6 gap-1 px-2 text-[11px] text-[var(--text-subtle)]"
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
          <div className="rounded-md border border-dashed border-[var(--border)] bg-[var(--bg)]/60 px-3 py-3 text-xs text-[var(--text-muted)]">
            {run.summary || run.goal || (isTerminal ? "No output recorded." : "Starting agent…")}
          </div>
        )}

        <AgentLiveCommandSnippet runId={runId} />

        {run.error && (
          <div
            role="alert"
            className="rounded-md border border-red-500/35 bg-red-500/10 px-2.5 py-1.5 text-[11px] text-[var(--danger)]"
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

      {/* Bottom Per-Agent Prompt Bar */}
      <div className="shrink-0 border-t border-[var(--border)] bg-[var(--bg-subtle)]/60 px-2.5 py-2">
        {attachments.length > 0 && (
          <div className="mb-1.5 flex flex-wrap items-center gap-1">
            {attachments.map((att, idx) => (
              <span
                key={`${att.name}-${idx}`}
                className="inline-flex max-w-[160px] items-center gap-1 rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]"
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
            className="h-7 w-7 shrink-0 text-[var(--text-muted)] hover:text-[var(--text)]"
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
                  : `Message ${run.title || adapterLabel}…`
                : "Completed — spawn a new agent to continue"
            }
            aria-label={`Message ${run.title || run.run_id}`}
            className="h-7 min-w-0 flex-1 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
          />
          <Button
            type="submit"
            size="icon"
            variant="secondary"
            disabled={!canSteer || !promptText.trim() || Boolean(steerStatus?.pending)}
            aria-label={`Send prompt to ${run.title || run.run_id}`}
            className="h-7 w-7 shrink-0"
          >
            <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </form>

        {steerStatus?.error && (
          <p role="alert" className="mt-1 text-[10px] text-[var(--danger)]">
            {steerStatus.error}
          </p>
        )}
      </div>
    </article>
  );
});
