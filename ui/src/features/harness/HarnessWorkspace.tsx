import {
  AlertTriangle,
  Command,
  LayoutGrid,
  Maximize2,
  PanelRight,
  Plus,
  RefreshCw,
  Search,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  isExternalCliAdapter,
  isTerminalHarnessStatus,
  useHarnessFocusedRunId,
  useHarnessGridFilter,
  useHarnessRunOrder,
  useHarnessSearchQuery,
  useHarnessSelectedNav,
  useHarnessStore,
  type HarnessGridFilter,
} from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type {
  HarnessAdapterId,
  HarnessModelRoute,
  HarnessPermissionMode,
  HarnessRunSummary,
} from "@/protocol/types";
import { AgentCard } from "./AgentCard";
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
  const runOrder = useHarnessRunOrder();
  const runsById = useHarnessStore((s) => s.runsById);
  const gridFilter = useHarnessGridFilter();
  const focusedRunId = useHarnessFocusedRunId();
  const activeRunId = useHarnessStore((s) => s.activeRunId);
  const shellLoading = useHarnessStore((s) => s.shellLoading);
  const searchQuery = useHarnessSearchQuery();
  const draftModelRoute = useHarnessStore((s) => s.draft.modelRoute);
  const draftPermissionMode = useHarnessStore((s) => s.draft.permissionMode);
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
  const setCommandPaletteOpen = useCleaStore((s) => s.setCommandPaletteOpen);
  const [confirmingClearAll, setConfirmingClearAll] = useState(false);

  const { counts, terminalCount, filteredRunIds } = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const bucketCounts: Record<HarnessGridFilter, number> = {
      all: 0,
      active: 0,
      idle: 0,
      completed: 0,
      cancelled: 0,
    };
    let finishedTerminal = 0;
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

    return { counts: bucketCounts, terminalCount: finishedTerminal, filteredRunIds: matched };
  }, [runOrder, runsById, gridFilter, searchQuery]);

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
      ? "grid h-full grid-cols-1 gap-3"
      : filteredRunIds.length === 2
        ? "grid h-full grid-cols-1 lg:grid-cols-2 gap-3"
        : filteredRunIds.length <= 4
          ? "grid h-full grid-cols-1 lg:grid-cols-2 lg:grid-rows-2 gap-3"
          : "grid grid-cols-1 lg:grid-cols-2 auto-rows-[minmax(360px,46vh)] gap-3";

  const showPromotedBanner = Boolean(draftSourceChatSessionId && draftGoal.trim());

  return (
    <section
      aria-label="Harness workspace"
      data-testid="harness-view"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)]"
    >
      {/* Top Bar: Search + Route/Permission Defaults */}
      <header className="flex h-11 shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] bg-[var(--surface)] px-3.5">
        <div className="relative flex min-w-0 max-w-md flex-1 items-center">
          <Search
            className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--text-subtle)]"
            aria-hidden="true"
          />
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search agents, projects, or commands…"
            aria-label="Search agents, projects, or commands"
            className="h-7.5 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] pl-8 pr-16 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
          />
          <button
            type="button"
            onClick={() => setCommandPaletteOpen(true)}
            aria-label="Open command palette"
            title="Command Palette (Ctrl+K)"
            className="absolute right-1.5 inline-flex items-center gap-0.5 rounded border border-[var(--border)] bg-[var(--surface)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-subtle)] hover:text-[var(--text)] cursor-pointer"
          >
            <Command className="h-2.5 w-2.5" aria-hidden="true" />
            <span>K</span>
          </button>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <select
            aria-label="Default model route"
            value={draftModelRoute}
            onChange={(e) => setDraft({ modelRoute: e.target.value as HarnessModelRoute })}
            title="Default model route for new agents"
            className="h-7.5 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2 text-xs font-medium text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="local_only">Local</option>
            <option value="auto">Auto</option>
            <option value="cloud">Cloud</option>
          </select>

          <select
            aria-label="Default permission mode"
            value={draftPermissionMode}
            onChange={(e) => setDraft({ permissionMode: e.target.value as HarnessPermissionMode })}
            title="Default permission policy for new agents"
            className="h-7.5 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2 text-xs font-medium text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="supervised">Supervised</option>
            <option value="auto_workspace_edits">Auto</option>
            <option value="auto_safe">Auto Safe</option>
            <option value="full_access">Full Access</option>
          </select>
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
          {/* Workspace Filter & View Controls */}
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg)] px-3.5 py-2">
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
                      "inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs transition-colors cursor-pointer",
                      active
                        ? "border-[var(--border-strong)] bg-[var(--surface)] font-medium text-[var(--text)]"
                        : "border-transparent text-[var(--text-muted)] hover:bg-[var(--surface)]/60 hover:text-[var(--text)]",
                    )}
                  >
                    <span>{opt.label}</span>
                    <span className="font-mono text-[10px] text-[var(--text-subtle)]">
                      {counts[opt.id]}
                    </span>
                  </button>
                );
              })}
            </div>

            <div className="flex items-center gap-1.5">
              <div
                role="group"
                aria-label="Workspace layout"
                className="inline-flex rounded-md border border-[var(--border)] bg-[var(--bg-subtle)] p-0.5"
              >
                <button
                  type="button"
                  aria-pressed={!effectiveFocusedRunId}
                  onClick={() => setFocusedRunId(null)}
                  title="Grid view"
                  aria-label="Grid view"
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded px-2 text-[11px] transition-colors cursor-pointer",
                    !effectiveFocusedRunId
                      ? "bg-[var(--surface)] font-medium text-[var(--text)]"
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
                    "inline-flex h-6 items-center gap-1 rounded px-2 text-[11px] transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-45",
                    effectiveFocusedRunId
                      ? "bg-[var(--surface)] font-medium text-[var(--text)]"
                      : "text-[var(--text-muted)] hover:text-[var(--text)]",
                  )}
                >
                  <Maximize2 className="h-3 w-3" aria-hidden="true" />
                  <span className="hidden sm:inline">Focus</span>
                </button>
              </div>

              <Button
                size="icon"
                variant="outline"
                disabled={shellLoading}
                onClick={() => {
                  void loadShellSnapshot();
                  void loadAdapters();
                }}
                aria-label="Refresh agents"
                title="Refresh agents and runtimes"
                data-testid="harness-refresh-agents"
                className="h-7 w-7 text-[var(--text-muted)] hover:text-[var(--text)]"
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
                    className="inline-flex items-center gap-1 rounded-md border border-red-500/40 bg-red-500/10 px-1.5 py-0.5"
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
                      className="h-6 px-2 text-[11px]"
                    >
                      Confirm Clear All
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setConfirmingClearAll(false)}
                      data-testid="harness-clear-all-cancel-btn"
                      className="h-6 px-1.5 text-[11px]"
                    >
                      Cancel
                    </Button>
                  </div>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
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
                        ? "Clear finished/idle headless CLI runs"
                        : "Stop and remove all active agents (asks confirmation)"
                    }
                    data-testid="harness-clear-agents"
                    className="h-7 gap-1 px-2 text-xs text-[var(--text-muted)] hover:text-[var(--danger)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span className="hidden sm:inline">
                      {terminalCount > 0 ? "Clear" : "Clear All"}
                    </span>
                  </Button>
                ))}

              <Button
                size="sm"
                variant={inspectorOpen ? "secondary" : "outline"}
                aria-pressed={inspectorOpen}
                aria-label="Toggle inspector drawer"
                onClick={onToggleInspector}
                className="h-7 gap-1 px-2 text-xs"
              >
                <PanelRight className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">Inspector</span>
              </Button>

              <Button
                size="sm"
                variant="default"
                onClick={() => onOpenNewAgent()}
                className="h-7 gap-1 px-2.5 text-xs"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                <span>New Agent</span>
              </Button>
            </div>
          </div>

          {showPromotedBanner && (
            <div
              data-testid="harness-promoted-draft-bar"
              className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-subtle)] px-3.5 py-2 text-xs"
            >
              <span className="truncate text-[var(--text-muted)]">
                Promoted from Chat:{" "}
                <strong className="font-medium text-[var(--text)]">{draftGoal}</strong>
              </span>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button
                  size="sm"
                  variant="default"
                  onClick={() => onOpenNewAgent({ goal: draftGoal })}
                  className="h-6.5 px-2 text-[11px]"
                >
                  Configure &amp; Launch
                </Button>
                <button
                  type="button"
                  aria-label="Dismiss promoted draft"
                  onClick={() => setDraft({ sourceChatSessionId: null, goal: "" })}
                  className="rounded p-1 text-[var(--text-subtle)] hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>
          )}

          {/* Multi-Agent Grid or Single-Agent Focus Area */}
          <div data-testid="harness-agent-grid" className="min-h-0 flex-1 overflow-y-auto p-3">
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
                <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-lg border border-[var(--border-strong)] bg-[var(--surface)]">
                  <Terminal className="h-4 w-4 text-[var(--text-muted)]" aria-hidden="true" />
                </div>
                <h2 className="text-sm font-medium text-[var(--text)]">
                  {counts.all === 0 ? "No active agents" : "No matching agents"}
                </h2>
                <p className="mt-1 max-w-sm text-xs text-[var(--text-subtle)]">
                  {counts.all === 0
                    ? "Launch a headless CLI agent here or ask Clea in the Commander panel to spin one up."
                    : "Adjust your status filter or search query to view other agent runs."}
                </p>
                <div className="mt-4 flex items-center gap-2">
                  {counts.all === 0 ? (
                    <Button size="sm" onClick={() => onOpenNewAgent()} className="gap-1.5">
                      <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>New Agent</span>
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
