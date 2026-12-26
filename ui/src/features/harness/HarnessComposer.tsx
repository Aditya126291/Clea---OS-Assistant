import {
  ArrowUp,
  Compass,
  FolderGit2,
  Play,
  Plus,
  ShieldAlert,
  ShieldQuestion,
} from "lucide-react";
import { useState, type KeyboardEvent } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  isTerminalHarnessStatus,
  useHarnessActiveRunId,
  useHarnessPendingApprovals,
  useHarnessRun,
  useHarnessStore,
  type HarnessPendingApproval,
} from "@/protocol/harnessStore";
import type {
  ApprovalDecision,
  HarnessApprovalScope,
  HarnessInteractionMode,
  HarnessModelRoute,
  HarnessPermissionMode,
} from "@/protocol/types";

interface ApprovalBannerProps {
  approval: HarnessPendingApproval;
  hasWorkspace: boolean;
  onApprove: (approvalId: string, decision: ApprovalDecision, scope?: HarnessApprovalScope) => void;
}

function ApprovalBanner({ approval, hasWorkspace, onApprove }: ApprovalBannerProps) {
  const [confirmingDestructive, setConfirmingDestructive] = useState(false);

  const isDestructive = approval.riskLevel === "destructive";
  const isSubmitting = approval.status === "submitting";

  const riskBadgeVariant = isDestructive
    ? "danger"
    : approval.riskLevel === "reversible"
      ? "warning"
      : "neutral";

  const handleAllowClick = (scope: HarnessApprovalScope = "once") => {
    if (isDestructive && !confirmingDestructive) {
      setConfirmingDestructive(true);
      return;
    }
    setConfirmingDestructive(false);
    onApprove(approval.approvalId, "allow", scope);
  };

  const handleDenyClick = () => {
    setConfirmingDestructive(false);
    onApprove(approval.approvalId, "deny", "once");
  };

  return (
    <div
      role="region"
      aria-label={`Harness approval request for ${approval.tool}`}
      data-testid={`harness-approval-banner-${approval.approvalId}`}
      className={cn(
        "mb-2.5 rounded-xl border p-3 text-xs shadow-xs",
        isDestructive ? "border-red-500/45 bg-red-500/5" : "border-amber-500/40 bg-amber-500/5",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {isDestructive ? (
            <ShieldAlert className="h-4 w-4 text-[var(--danger)]" aria-hidden="true" />
          ) : (
            <ShieldQuestion className="h-4 w-4 text-[var(--warning)]" aria-hidden="true" />
          )}
          <span className="font-semibold text-[var(--text)]">
            Approval required: <code className="font-mono">{approval.tool}</code>
          </span>
        </div>
        <Badge variant={riskBadgeVariant}>{approval.riskLevel}</Badge>
      </div>

      {approval.reason && (
        <p className="mt-1 text-[11px] text-[var(--text-muted)]">{approval.reason}</p>
      )}

      {Object.keys(approval.arguments).length > 0 && (
        <pre className="mt-2 max-h-28 overflow-auto rounded border border-[var(--border)] bg-[var(--surface)] p-2 font-mono text-[11px] text-[var(--text-muted)]">
          {JSON.stringify(approval.arguments, null, 2)}
        </pre>
      )}

      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
        {isSubmitting ? (
          <span className="text-[11px] text-[var(--text-subtle)]">Sending decision…</span>
        ) : (
          <>
            <span className="text-[11px] text-[var(--text-subtle)]">
              {confirmingDestructive
                ? "Destructive action: click again to confirm execution."
                : `Timeout: ${Math.round(approval.timeoutSeconds)}s`}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              {confirmingDestructive ? (
                <>
                  <Button size="sm" variant="ghost" onClick={() => setConfirmingDestructive(false)}>
                    Cancel
                  </Button>
                  <Button size="sm" variant="destructive" onClick={() => handleAllowClick("once")}>
                    Confirm Destructive Action
                  </Button>
                </>
              ) : (
                <>
                  <Button size="sm" variant="outline" onClick={handleDenyClick}>
                    Deny
                  </Button>
                  {!isDestructive && hasWorkspace && (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => handleAllowClick("session_workspace")}
                    >
                      Allow Workspace
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant={isDestructive ? "destructive" : "default"}
                    onClick={() => handleAllowClick("once")}
                  >
                    Allow
                  </Button>
                </>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

const PERMISSION_OPTIONS: Array<{ value: HarnessPermissionMode; label: string }> = [
  { value: "supervised", label: "Supervised" },
  { value: "auto_workspace_edits", label: "Auto Workspace Edits" },
  { value: "auto_safe", label: "Auto Safe" },
  { value: "full_access", label: "Full Access" },
];

const ROUTE_OPTIONS: Array<{ value: HarnessModelRoute; label: string }> = [
  { value: "auto", label: "Auto" },
  { value: "local_only", label: "Local Only" },
  { value: "cloud", label: "Cloud" },
];

export function HarnessComposer() {
  const activeRunId = useHarnessActiveRunId();
  const activeRun = useHarnessRun(activeRunId);
  const pendingApprovals = useHarnessPendingApprovals(activeRunId);
  const runSnapshotLoading = useHarnessStore((s) => s.runSnapshotLoading);
  const draft = useHarnessStore((s) => s.draft);
  const creatingRun = useHarnessStore((s) => s.creatingRun);
  const modeUpdating = useHarnessStore((s) =>
    activeRunId ? Boolean(s.modeUpdatingByRun[activeRunId]) : false,
  );
  const steerStatus = useHarnessStore((s) =>
    activeRunId ? s.steerStatusByRun[activeRunId] : undefined,
  );
  const setDraft = useHarnessStore((s) => s.setDraft);
  const createRun = useHarnessStore((s) => s.createRun);
  const steerRun = useHarnessStore((s) => s.steerRun);
  const setRunMode = useHarnessStore((s) => s.setRunMode);
  const approveRun = useHarnessStore((s) => s.approveRun);
  const startNewRunDraft = useHarnessStore((s) => s.startNewRunDraft);

  const [steerDraftByRun, setSteerDraftByRun] = useState<Record<string, string>>({});
  const [showWorkspaceInput, setShowWorkspaceInput] = useState(false);

  const steerInput = activeRunId ? (steerDraftByRun[activeRunId] ?? "") : "";
  const setSteerInputForActiveRun = (value: string) => {
    if (!activeRunId) return;
    setSteerDraftByRun((prev) => ({ ...prev, [activeRunId]: value }));
  };

  const isTerminal = activeRun ? isTerminalHarnessStatus(activeRun.status) : false;
  const isActiveRunSelected = Boolean(activeRunId && activeRun);
  const isLoadingSelectedRun = Boolean(activeRunId && !activeRun && runSnapshotLoading);
  const modeControlsDisabled =
    (isActiveRunSelected && isTerminal) || isLoadingSelectedRun || modeUpdating;

  const currentInteractionMode: HarnessInteractionMode =
    activeRun?.interaction_mode ?? draft.interactionMode;
  const currentPermissionMode: HarnessPermissionMode =
    activeRun?.permission_mode ?? draft.permissionMode;
  const currentModelRoute: HarnessModelRoute = activeRun?.model_route ?? draft.modelRoute;

  const handleInteractionModeChange = (mode: HarnessInteractionMode) => {
    if (isActiveRunSelected && activeRunId) {
      if (isTerminal) return;
      void setRunMode(activeRunId, { interaction_mode: mode });
    } else {
      setDraft({ interactionMode: mode });
    }
  };

  const handlePermissionModeChange = (mode: HarnessPermissionMode) => {
    if (isActiveRunSelected && activeRunId) {
      if (isTerminal) return;
      void setRunMode(activeRunId, { permission_mode: mode });
    } else {
      setDraft({ permissionMode: mode });
    }
  };

  const handleModelRouteChange = (route: HarnessModelRoute) => {
    if (isActiveRunSelected && activeRunId) {
      if (isTerminal) return;
      void setRunMode(activeRunId, { model_route: route });
    } else {
      setDraft({ modelRoute: route });
    }
  };

  const handleCreateSubmit = async () => {
    if (creatingRun || !draft.goal.trim()) return;
    await createRun();
  };

  const handleSteerSubmit = async () => {
    if (!activeRunId || isTerminal || steerStatus?.pending || !steerInput.trim()) return;
    const targetRunId = activeRunId;
    const text = steerInput.trim();
    const ok = await steerRun(targetRunId, text);
    if (ok) {
      setSteerDraftByRun((prev) => ({ ...prev, [targetRunId]: "" }));
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (isActiveRunSelected && !isTerminal) {
        void handleSteerSubmit();
      } else if (!isActiveRunSelected) {
        void handleCreateSubmit();
      }
    }
  };

  const handleApprove = (
    approvalId: string,
    decision: ApprovalDecision,
    scope: HarnessApprovalScope = "once",
  ) => {
    if (!activeRunId) return;
    void approveRun(activeRunId, approvalId, decision, scope);
  };

  return (
    <div
      data-testid="harness-composer"
      className="shrink-0 border-t border-[var(--border)] bg-[var(--bg)] px-4 py-3"
    >
      <div className="mx-auto max-w-3xl">
        {pendingApprovals.map((approval) => (
          <ApprovalBanner
            key={approval.approvalId}
            approval={approval}
            hasWorkspace={Boolean(activeRun?.workspace_path)}
            onApprove={handleApprove}
          />
        ))}

        {/* Control strip: Plan|Execute, 4-tier Permission Mode, Auto|Local Only|Cloud */}
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <div
              role="group"
              aria-label="Interaction mode"
              className="inline-flex rounded-md border border-[var(--border)] bg-[var(--bg-subtle)] p-0.5"
            >
              {(["plan", "execute"] as const).map((mode) => {
                const selected = currentInteractionMode === mode;
                return (
                  <button
                    key={mode}
                    type="button"
                    disabled={modeControlsDisabled}
                    aria-pressed={selected}
                    onClick={() => handleInteractionModeChange(mode)}
                    title={
                      isTerminal
                        ? "Mode cannot be changed on a finished run"
                        : mode === "plan"
                          ? "Read-only planning before execution"
                          : "Execute tools according to permission mode"
                    }
                    className={cn(
                      "rounded px-2 py-1 text-[11px] font-medium capitalize transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-50",
                      selected
                        ? "bg-[var(--surface)] text-[var(--text)] shadow-xs"
                        : "text-[var(--text-muted)] hover:text-[var(--text)]",
                    )}
                  >
                    {mode === "plan" ? "Plan" : "Execute"}
                  </button>
                );
              })}
            </div>

            <label className="inline-flex items-center gap-1.5 text-[11px] text-[var(--text-subtle)]">
              <span className="sr-only">Permission mode</span>
              <select
                aria-label="Permission mode"
                disabled={modeControlsDisabled}
                value={currentPermissionMode}
                onChange={(e) =>
                  handlePermissionModeChange(e.target.value as HarnessPermissionMode)
                }
                title={
                  isTerminal
                    ? "Permission mode cannot be changed on a finished run"
                    : "Runtime permission policy"
                }
                className="h-7 rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 text-[11px] font-medium text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
              >
                {PERMISSION_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>

            <label className="inline-flex items-center gap-1.5 text-[11px] text-[var(--text-subtle)]">
              <span className="sr-only">Model route</span>
              <select
                aria-label="Model route"
                disabled={modeControlsDisabled}
                value={currentModelRoute}
                onChange={(e) => handleModelRouteChange(e.target.value as HarnessModelRoute)}
                title={
                  isTerminal
                    ? "Model route cannot be changed on a finished run"
                    : "Local-first vs cloud model routing policy"
                }
                className="h-7 rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 text-[11px] font-medium text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
              >
                {ROUTE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {!isActiveRunSelected && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setShowWorkspaceInput((v) => !v)}
              className="h-7 gap-1 px-2 text-[11px]"
            >
              <FolderGit2 className="h-3.5 w-3.5" aria-hidden="true" />
              {draft.workspacePath ? "Workspace set" : "Workspace"}
            </Button>
          )}

          {isActiveRunSelected && isTerminal && (
            <span className="text-[11px] text-[var(--text-subtle)]">
              Run finished ({activeRun?.status}) — mode controls locked
            </span>
          )}

          {isActiveRunSelected && activeRun?.status === "awaiting_plan" && activeRunId && (
            <Button
              size="sm"
              variant="default"
              disabled={modeUpdating}
              onClick={() => void setRunMode(activeRunId, { interaction_mode: "execute" })}
              className="h-7 gap-1 px-2.5 text-[11px]"
            >
              <Play className="h-3 w-3" aria-hidden="true" />
              Start Execution
            </Button>
          )}
        </div>

        {!isActiveRunSelected && showWorkspaceInput && (
          <div className="mb-2">
            <input
              type="text"
              value={draft.workspacePath}
              onChange={(e) => setDraft({ workspacePath: e.target.value })}
              placeholder="Optional workspace directory path…"
              aria-label="Workspace directory path"
              className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--surface)] px-2.5 font-mono text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
            />
          </div>
        )}

        {/* Input box: Loading vs New Run vs Mid-Flight Steer vs Terminal Run footer */}
        {isLoadingSelectedRun ? (
          <div className="flex items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2.5 text-xs text-[var(--text-subtle)]">
            <span>Loading run state…</span>
          </div>
        ) : isActiveRunSelected && isTerminal ? (
          <div className="flex items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs">
            <span className="text-[var(--text-muted)]">
              Start a new run to execute another goal or re-run with updated settings.
            </span>
            <div className="flex items-center gap-2">
              {activeRun?.goal && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    startNewRunDraft({
                      goal: activeRun.goal,
                      workspacePath: activeRun.workspace_path ?? "",
                    })
                  }
                >
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                  Re-run Goal
                </Button>
              )}
              <Button size="sm" onClick={() => startNewRunDraft({ goal: "" })}>
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                New Run
              </Button>
            </div>
          </div>
        ) : isActiveRunSelected ? (
          <div>
            <form
              className="flex items-end gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-2 focus-within:border-[var(--border-strong)]"
              onSubmit={(e) => {
                e.preventDefault();
                void handleSteerSubmit();
              }}
            >
              <Compass
                className="mb-2 ml-1.5 h-4 w-4 shrink-0 text-[var(--ring)]"
                aria-hidden="true"
              />
              <textarea
                rows={1}
                value={steerInput}
                onChange={(e) => setSteerInputForActiveRun(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={
                  activeRun?.status === "awaiting_plan"
                    ? "Refine the proposed plan, or click Approve & Execute…"
                    : "Queue a mid-flight steering instruction…"
                }
                aria-label="Steer active run"
                className="max-h-32 min-h-[34px] min-w-0 flex-1 resize-none bg-transparent px-1 py-1.5 text-sm text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
              />
              <Button
                type="submit"
                size="sm"
                disabled={!steerInput.trim() || Boolean(steerStatus?.pending)}
                aria-label="Send steering instruction"
                className="shrink-0 gap-1"
              >
                <span>Steer</span>
                <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            </form>
            {steerStatus?.lastMessage && (
              <p className="mt-1 px-1 text-[11px] text-[var(--text-subtle)]">
                {steerStatus.lastMessage}
              </p>
            )}
            {steerStatus?.error && (
              <p role="alert" className="mt-1 px-1 text-[11px] text-[var(--danger)]">
                {steerStatus.error}
              </p>
            )}
          </div>
        ) : (
          <form
            className="flex items-end gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-2 focus-within:border-[var(--border-strong)]"
            onSubmit={(e) => {
              e.preventDefault();
              void handleCreateSubmit();
            }}
          >
            <textarea
              rows={2}
              value={draft.goal}
              onChange={(e) => setDraft({ goal: e.target.value })}
              onKeyDown={handleKeyDown}
              placeholder="Describe a multi-step desktop, browser, or workspace goal…"
              aria-label="Harness run goal"
              className="max-h-36 min-h-[44px] min-w-0 flex-1 resize-none bg-transparent px-2 py-1.5 text-sm text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
            />
            <Button
              type="submit"
              size="sm"
              disabled={!draft.goal.trim() || creatingRun}
              aria-label="Start harness run"
              className="shrink-0 gap-1.5"
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{creatingRun ? "Starting…" : "Start Run"}</span>
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
