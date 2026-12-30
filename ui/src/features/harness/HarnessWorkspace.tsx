import {
  AlertTriangle,
  LayoutGrid,
  Maximize2,
  PanelRight,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  isExternalCliAdapter,
  isTerminalHarnessStatus,
  useHarnessActiveProjectPath,
  useHarnessFocusedRunId,
  useHarnessGridFilter,
  useHarnessProjects,
  useHarnessRunOrder,
  useHarnessSearchQuery,
  useHarnessSelectedNav,
  useHarnessStore,
  type HarnessGridFilter,
} from "@/protocol/harnessStore";
import type { HarnessAdapterId, HarnessRunSummary } from "@/protocol/types";
import { AgentCard } from "./AgentCard";
import { workspaceBasename } from "./harnessHelpers";
import { HarnessSubViews } from "./HarnessSubViews";
import type { InspectorTab } from "./InspectorPanel";

function classifyRunBucket(run: HarnessRunSummary): Exclude<HarnessGridFilter, "all"> {
  if (run.status === "cancelled") {
    return "cancelled";
  }
  if (run.status === "running" || run.status === "queued" || run.status === "awaiting_approval") {
    return "active";
  }
  if (
    run.status === "awaiting_plan" ||
    run.status === "paused" ||
    (isExternalCliAdapter(run.adapter) && run.status === "succeeded")
  ) {
    return "idle";
  }
  return "completed";
}

function matchesFilter(run: HarnessRunSummary, filter: HarnessGridFilter): boolean {
  if (filter === "all") return true;
  return classifyRunBucket(run) === filter;
}

export interface HarnessWorkspaceProps {
  inspectorOpen: boolean;
  onToggleInspector: () => void;
  onInspectAgent: (runId: string, tab?: InspectorTab, itemId?: string) => void;
  onOpenNewAgent: (prefill?: {
    workspacePath?: string | null;
    goal?: string;
    adapter?: HarnessAdapterId;
  }) => void;
}

const FILTER_OPTIONS: Array<{ id: HarnessGridFilter; label: string }> = [
  { id: "all", label: "All" },
  { id: "active", label: "Active" },
  { id: "idle", label: "Idle" },
  { id: "completed", label: "Completed" },
  { id: "cancelled", label: "Cancelled" },
];

export function HarnessWorkspace({
  inspectorOpen,
  onToggleInspector,
  onInspectAgent,
  onOpenNewAgent,
}: HarnessWorkspaceProps) {
  const selectedNav = useHarnessSelectedNav();
  const projects = useHarnessProjects();
  const activeProjectPath = useHarnessActiveProjectPath();
  const runOrder = useHarnessRunOrder();
  const runsById = useHarnessStore((s) => s.runsById);
  const pendingApprovalsByRun = useHarnessStore((s) => s.pendingApprovalsByRun);
  const gridFilter = useHarnessGridFilter();
  const focusedRunId = useHarnessFocusedRunId();
  const activeRunId = useHarnessStore((s) => s.activeRunId);
  const shellLoading = useHarnessStore((s) => s.shellLoading);
  const searchQuery = useHarnessSearchQuery();
  const draftGoal = useHarnessStore((s) => s.draft.goal);
  const draftSourceChatSessionId = useHarnessStore((s) => s.draft.sourceChatSessionId);
  const setGridFilter = useHarnessStore((s) => s.setGridFilter);
  const setFocusedRunId = useHarnessStore((s) => s.setFocusedRunId);
  const setSearchQuery = useHarnessStore((s) => s.setSearchQuery);
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setDraft = useHarnessStore((s) => s.setDraft);
  const loadShellSnapshot = useHarnessStore((s) => s.loadShellSnapshot);
  const loadAdapters = useHarnessStore((s) => s.loadAdapters);
  const clearRuns = useHarnessStore((s) => s.clearRuns);
  const [confirmingClearAll, setConfirmingClearAll] = useState(false);

  const activeProjectName = useMemo(() => {
    if (!activeProjectPath) return "Workspace";
    const found = projects.find((p) => p.path === activeProjectPath);
    return found?.name || workspaceBasename(activeProjectPath) || "Workspace";
  }, [activeProjectPath, projects]);

  const { counts, terminalCount, needsYouCount, filteredRunIds } = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const bucketCounts: Record<HarnessGridFilter, number> = {
      all: 0,
      active: 0,
      idle: 0,
      completed: 0,
      cancelled: 0,
    };
    let finishedTerminal = 0;
    let awaitingUser = 0;
    const matched: string[] = [];

    for (const id of runOrder) {
      const run = runsById[id];
      if (!run) continue;
      bucketCounts.all += 1;
      const bucket = classifyRunBucket(run);
      bucketCounts[bucket] += 1;
      if (isTerminalHarnessStatus(run.status)) {
        finishedTerminal += 1;
      }
      const hasPendingAppr = (pendingApprovalsByRun[id]?.length ?? 0) > 0;
      if (run.status === "awaiting_approval" || run.status === "awaiting_plan" || hasPendingAppr) {
        awaitingUser += 1;
      }

      if (!matchesFilter(run, gridFilter)) continue;
      if (query) {
        const hay = [
          run.title ?? "",
          run.goal ?? "",
          run.adapter ?? "",
          run.workspace_path ?? "",
          run.branch_name ?? "",
          run.status ?? "",
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(query)) continue;
      }
      matched.push(id);
    }

    return {
      counts: bucketCounts,
      terminalCount: finishedTerminal,
      needsYouCount: awaitingUser,
      filteredRunIds: matched,
    };
  }, [runOrder, runsById, pendingApprovalsByRun, gridFilter, searchQuery]);

  const showClearAllConfirm = confirmingClearAll && counts.all > 0 && terminalCount === 0;

  const handleToggleFocus = useCallback(
    (runId: string) => {
      setFocusedRunId(focusedRunId === runId ? null : runId);
    },
    [focusedRunId, setFocusedRunId],
  );

  const handleFocusFromSubView = useCallback(
    (runId: string) => {
      setSelectedNav("workspace");
      setFocusedRunId(runId);
    },
    [setSelectedNav, setFocusedRunId],
  );

  const effectiveFocusedRunId = focusedRunId && runsById[focusedRunId] ? focusedRunId : null;

  const gridClass =
    filteredRunIds.length <= 1
      ? "grid h-full grid-cols-1 gap-4"
      : filteredRunIds.length === 2
        ? "grid h-full grid-cols-1 lg:grid-cols-2 gap-4"
        : filteredRunIds.length <= 4
          ? "grid h-full grid-cols-1 lg:grid-cols-2 lg:grid-rows-2 gap-4"
          : "grid grid-cols-1 lg:grid-cols-2 auto-rows-[minmax(360px,46vh)] gap-4";

  const showPromotedBanner = Boolean(draftSourceChatSessionId && draftGoal.trim());

  const subViewTitle =
    selectedNav === "projects"
      ? "Projects"
      : selectedNav === "agents"
        ? "Agents & Runtimes"
        : selectedNav === "workflows"
          ? "Workflows"
          : selectedNav === "tools"
            ? "Tools"
            : selectedNav === "settings"
              ? "Harness Settings"
              : activeProjectName;

  return (
    <section
      aria-label="Harness workspace"
      data-testid="harness-view"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)]"
    >
      {/* Calm Single Header matching Mockup */}
      <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] px-5">
        <div className="min-w-0">
          <h1
            title={selectedNav === "workspace" ? (activeProjectPath ?? undefined) : undefined}
            className="truncate text-[15px] font-semibold tracking-tight text-[var(--text)]"
          >
            {subViewTitle}
          </h1>
          {selectedNav === "workspace" && (
            <p className="text-[11px] text-[var(--text-subtle)]">
              {counts.all === 0 ? (
                "No active agents"
              ) : (
                <>
                  <span>
                    {counts.all} {counts.all === 1 ? "agent" : "agents"}
                  </span>
                  {needsYouCount > 0 && (
                    <>
                      <span> · </span>
                      <span className="font-medium text-[var(--warning)]">
                        {needsYouCount} needs you
                      </span>
                    </>
                  )}
                </>
              )}
            </p>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {selectedNav === "workspace" && (
            <>
              <div
                role="group"
                aria-label="Workspace layout"
                className="inline-flex rounded-full border border-[var(--border)] bg-[var(--surface)] p-0.5"
              >
                <button
                  type="button"
                  aria-pressed={!effectiveFocusedRunId}
                  onClick={() => setFocusedRunId(null)}
                  title="Grid view"
                  aria-label="Grid view"
                  className={cn(
                    "inline-flex h-7 items-center gap-1.5 rounded-full px-3 text-xs font-medium transition-colors cursor-pointer",
                    !effectiveFocusedRunId
                      ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                      : "text-[var(--text-muted)] hover:text-[var(--text)]",
                  )}
                >
                  <LayoutGrid className="h-3 w-3" aria-hidden="true" />
                  <span className="hidden sm:inline">Grid</span>
                </button>
                <button
                  type="button"
                  aria-pressed={Boolean(effectiveFocusedRunId)}
                  disabled={!effectiveFocusedRunId && filteredRunIds.length === 0}
                  onClick={() => {
                    const target =
                      effectiveFocusedRunId ?? activeRunId ?? filteredRunIds[0] ?? null;
                    if (target) setFocusedRunId(target);
                  }}
                  title="Focus single agent"
                  aria-label="Single agent focus view"
                  className={cn(
                    "inline-flex h-7 items-center gap-1.5 rounded-full px-3 text-xs font-medium transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-40",
                    effectiveFocusedRunId
                      ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                      : "text-[var(--text-muted)] hover:text-[var(--text)]",
                  )}
                >
                  <Maximize2 className="h-3 w-3" aria-hidden="true" />
                  <span className="hidden sm:inline">Focus</span>
                </button>
              </div>

              <Button
                size="sm"
                variant="default"
                onClick={() => onOpenNewAgent()}
                className="h-8.5 gap-1.5 rounded-xl px-3.5 text-xs font-medium"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                <span>New task</span>
              </Button>
            </>
          )}
        </div>
      </header>

      {selectedNav !== "workspace" ? (
        <HarnessSubViews
          onOpenNewAgent={onOpenNewAgent}
          onFocusAgent={handleFocusFromSubView}
          onInspectAgent={onInspectAgent}
        />
      ) : (
        <>
          {/* Lightweight Secondary Strip: Status Filters, Quiet Search & Utilities */}
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--border)]/70 bg-[var(--bg)] px-5 py-2">
            <div
              role="tablist"
              aria-label="Filter agents by status"
              className="flex flex-wrap items-center gap-1"
            >
              {FILTER_OPTIONS.map((opt) => {
                const active = gridFilter === opt.id;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setGridFilter(opt.id)}
                    className={cn(
                      "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs transition-colors cursor-pointer",
                      active
                        ? "bg-[var(--accent-soft)] font-medium text-[var(--text)]"
                        : "text-[var(--text-muted)] hover:bg-[var(--surface)] hover:text-[var(--text)]",
                    )}
                  >
                    <span>{opt.label}</span>
                    <span
                      className={cn(
                        "text-[10px]",
                        active ? "text-[var(--accent)]" : "text-[var(--text-subtle)]",
                      )}
                    >
                      {counts[opt.id]}
                    </span>
                  </button>
                );
              })}
            </div>

            <div className="flex items-center gap-1.5">
              <div className="relative hidden md:flex items-center">
                <Search
                  className="pointer-events-none absolute left-2.5 h-3 w-3 text-[var(--text-subtle)]"
                  aria-hidden="true"
                />
                <input
                  type="search"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="Filter…"
                  aria-label="Search agents, projects, or commands"
                  className="h-7 w-36 rounded-lg border border-[var(--border)] bg-[var(--surface)]/70 pl-7 pr-2 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] transition-all focus:w-48 focus:border-[var(--accent-border)] focus:outline-none"
                />
              </div>

              <Button
                size="icon"
                variant="ghost"
                disabled={shellLoading}
                onClick={() => {
                  void loadShellSnapshot();
                  void loadAdapters();
                }}
                aria-label="Refresh agents"
                title="Refresh agents and runtimes"
                data-testid="harness-refresh-agents"
                className="h-7 w-7 rounded-lg text-[var(--text-muted)] hover:text-[var(--text)]"
              >
                <RefreshCw
                  className={cn("h-3.5 w-3.5", shellLoading && "animate-spin")}
                  aria-hidden="true"
                />
              </Button>

              {counts.all > 0 &&
                (showClearAllConfirm ? (
                  <div
                    role="alertdialog"
                    aria-label="Confirm clearing active agents"
                    data-testid="harness-clear-all-confirm"
                    className="inline-flex items-center gap-1 rounded-xl border border-red-500/40 bg-[var(--danger-soft)] px-2 py-0.5"
                  >
                    <AlertTriangle
                      className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]"
                      aria-hidden="true"
                    />
                    <span className="text-[11px] font-medium text-[var(--danger)]">
                      Stop {counts.active > 0 ? counts.active : counts.all} active?
                    </span>
                    <Button
                      size="sm"
                      variant="destructive"
                      onClick={() => {
                        setConfirmingClearAll(false);
                        void clearRuns(true);
                      }}
                      data-testid="harness-clear-all-confirm-btn"
                      className="h-6 rounded-lg px-2 text-[11px]"
                    >
                      Confirm Clear All
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setConfirmingClearAll(false)}
                      data-testid="harness-clear-all-cancel-btn"
                      className="h-6 rounded-lg px-1.5 text-[11px]"
                    >
                      Cancel
                    </Button>
                  </div>
                ) : (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      if (terminalCount > 0) {
                        void clearRuns(false);
                      } else {
                        setConfirmingClearAll(true);
                      }
                    }}
                    aria-label={terminalCount > 0 ? "Clear finished agents" : "Clear all agents"}
                    title={
                      terminalCount > 0
                        ? "Clear finished runs"
                        : "Stop and remove all active agents"
                    }
                    data-testid="harness-clear-agents"
                    className="h-7 gap-1 rounded-lg px-2 text-xs text-[var(--text-muted)] hover:text-[var(--danger)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span className="hidden sm:inline">
                      {terminalCount > 0 ? "Clear" : "Clear All"}
                    </span>
                  </Button>
                ))}

              <Button
                size="sm"
                variant={inspectorOpen ? "secondary" : "ghost"}
                aria-pressed={inspectorOpen}
                aria-label="Toggle inspector drawer"
                onClick={onToggleInspector}
                className={cn(
                  "h-7 gap-1 rounded-lg px-2 text-xs",
                  inspectorOpen && "border-[var(--accent-border)] text-[var(--accent)]",
                )}
              >
                <PanelRight className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">Inspector</span>
              </Button>
            </div>
          </div>

          {showPromotedBanner && (
            <div
              data-testid="harness-promoted-draft-bar"
              className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--accent-border)] bg-[var(--accent-soft)] px-5 py-2.5 text-xs"
            >
              <span className="truncate text-[var(--text-muted)]">
                From Chat: <strong className="font-medium text-[var(--text)]">{draftGoal}</strong>
              </span>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button
                  size="sm"
                  variant="default"
                  onClick={() => onOpenNewAgent({ goal: draftGoal })}
                  className="h-7 rounded-lg px-2.5 text-[11px]"
                >
                  Configure &amp; Start
                </Button>
                <button
                  type="button"
                  aria-label="Dismiss promoted draft"
                  onClick={() => setDraft({ sourceChatSessionId: null, goal: "" })}
                  className="rounded-lg p-1 text-[var(--text-subtle)] hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>
          )}

          {/* Multi-Agent Grid or Single-Agent Focus Area */}
          <div data-testid="harness-agent-grid" className="min-h-0 flex-1 overflow-y-auto p-4">
            {effectiveFocusedRunId ? (
              <div className="grid h-full grid-cols-1">
                <AgentCard
                  runId={effectiveFocusedRunId}
                  isFocused
                  onToggleFocus={handleToggleFocus}
                  onInspect={onInspectAgent}
                />
              </div>
            ) : filteredRunIds.length === 0 ? (
              <div
                data-testid="harness-empty-state"
                className="flex h-full flex-col items-center justify-center px-6 text-center"
              >
                <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-2xl border border-[var(--border)] bg-[var(--surface)]">
                  <Sparkles className="h-5 w-5 text-[var(--accent)]" aria-hidden="true" />
                </div>
                <h2 className="text-base font-semibold tracking-tight text-[var(--text)]">
                  {counts.all === 0 ? "No active agents" : "No matching agents"}
                </h2>
                <p className="mt-1.5 max-w-sm text-xs leading-relaxed text-[var(--text-muted)]">
                  {counts.all === 0
                    ? "Start a task here or ask Clea on the right to spin up coding agents on your project."
                    : "Adjust the status filter or search term to see your other agents."}
                </p>
                <div className="mt-5 flex items-center gap-2">
                  {counts.all === 0 ? (
                    <Button size="sm" onClick={() => onOpenNewAgent()} className="gap-1.5">
                      <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>New task</span>
                    </Button>
                  ) : (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        setGridFilter("all");
                        setSearchQuery("");
                      }}
                    >
                      Clear filters
                    </Button>
                  )}
                </div>
              </div>
            ) : (
              <div className={gridClass}>
                {filteredRunIds.map((runId) => (
                  <AgentCard
                    key={runId}
                    runId={runId}
                    isFocused={false}
                    onToggleFocus={handleToggleFocus}
                    onInspect={onInspectAgent}
                  />
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  );
}
