import { Cpu, GitBranch, PanelRight, Square, Terminal, X } from "lucide-react";
import {
  startTransition,
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  isTerminalHarnessStatus,
  useHarnessActiveRunId,
  useHarnessRun,
  useHarnessStore,
  useHarnessTokenBudget,
} from "@/protocol/harnessStore";
import { CommandOutputDrawer } from "./CommandOutputDrawer";
import { ExecutionTimeline } from "./ExecutionTimeline";
import { HarnessComposer } from "./HarnessComposer";
import { InspectorPanel, type InspectorTab } from "./InspectorPanel";
import { RunsSidebar } from "./RunsSidebar";

const MIN_INSPECTOR_WIDTH = 260;
const MAX_INSPECTOR_WIDTH = 560;
const DEFAULT_INSPECTOR_WIDTH = 340;

interface RightPanelResizeHandleProps {
  width: number;
  onResize: (nextWidth: number) => void;
}

export function RightPanelResizeHandle({ width, onResize }: RightPanelResizeHandleProps) {
  const dragStartRef = useRef<{ startX: number; startWidth: number } | null>(null);
  const cleanupDragRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    return () => {
      cleanupDragRef.current?.();
      cleanupDragRef.current = null;
      dragStartRef.current = null;
    };
  }, []);

  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    cleanupDragRef.current?.();
    dragStartRef.current = { startX: e.clientX, startWidth: width };
    const onMove = (moveEv: PointerEvent) => {
      if (!dragStartRef.current) return;
      const delta = dragStartRef.current.startX - moveEv.clientX;
      const clamped = Math.min(
        MAX_INSPECTOR_WIDTH,
        Math.max(MIN_INSPECTOR_WIDTH, dragStartRef.current.startWidth + delta),
      );
      onResize(clamped);
    };
    const cleanup = () => {
      dragStartRef.current = null;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", cleanup);
      window.removeEventListener("pointercancel", cleanup);
      window.removeEventListener("blur", cleanup);
      cleanupDragRef.current = null;
    };
    cleanupDragRef.current = cleanup;
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", cleanup);
    window.addEventListener("pointercancel", cleanup);
    window.addEventListener("blur", cleanup);
  };

  const handleKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      onResize(Math.min(MAX_INSPECTOR_WIDTH, width + 24));
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      onResize(Math.max(MIN_INSPECTOR_WIDTH, width - 24));
    } else if (e.key === "Home") {
      e.preventDefault();
      onResize(MIN_INSPECTOR_WIDTH);
    } else if (e.key === "End") {
      e.preventDefault();
      onResize(MAX_INSPECTOR_WIDTH);
    }
  };

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-orientation="vertical"
      aria-label="Resize inspector panel"
      aria-valuemin={MIN_INSPECTOR_WIDTH}
      aria-valuemax={MAX_INSPECTOR_WIDTH}
      aria-valuenow={width}
      data-testid="right-panel-resize-handle"
      title="Drag or use arrow keys to resize inspector (double-click to reset)"
      onPointerDown={handlePointerDown}
      onDoubleClick={() => onResize(DEFAULT_INSPECTOR_WIDTH)}
      onKeyDown={handleKeyDown}
      className="group relative w-1.5 shrink-0 cursor-col-resize bg-transparent transition-colors hover:bg-[var(--ring)]/30 focus-visible:bg-[var(--ring)]/50"
    >
      <span
        aria-hidden="true"
        className="pointer-events-none absolute top-1/2 left-1/2 h-8 w-0.5 -translate-x-1/2 -translate-y-1/2 rounded-full bg-[var(--border-strong)] opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100"
      />
    </div>
  );
}

function formatCompactTokens(tokens: number): string {
  if (tokens >= 1000) return `${(tokens / 1000).toFixed(1)}K`;
  return String(tokens);
}

function statusBadgeVariant(
  status: string | undefined,
): "neutral" | "success" | "warning" | "danger" {
  switch (status) {
    case "succeeded":
      return "success";
    case "awaiting_approval":
    case "awaiting_plan":
      return "warning";
    case "failed":
      return "danger";
    default:
      return "neutral";
  }
}

export function HarnessView() {
  const activeRunId = useHarnessActiveRunId();
  const activeRun = useHarnessRun(activeRunId);
  const tokenBudget = useHarnessTokenBudget(activeRunId);
  const shellLoaded = useHarnessStore((s) => s.shellLoaded);
  const actionError = useHarnessStore((s) => s.actionError);
  const clearActionError = useHarnessStore((s) => s.clearActionError);
  const loadShellSnapshot = useHarnessStore((s) => s.loadShellSnapshot);
  const openRun = useHarnessStore((s) => s.openRun);
  const cancelRun = useHarnessStore((s) => s.cancelRun);
  const setRunMode = useHarnessStore((s) => s.setRunMode);
  const startNewRunDraft = useHarnessStore((s) => s.startNewRunDraft);
  const selectItem = useHarnessStore((s) => s.selectItem);

  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [inspectorWidth, setInspectorWidth] = useState(DEFAULT_INSPECTOR_WIDTH);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("context");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [focusedCommandItemId, setFocusedCommandItemId] = useState<string | null>(null);

  useEffect(() => {
    if (!shellLoaded) {
      void loadShellSnapshot();
    }
  }, [shellLoaded, loadShellSnapshot]);

  const handleSelectRun = useCallback(
    (runId: string) => {
      startTransition(() => {
        setFocusedCommandItemId(null);
        void openRun(runId);
      });
    },
    [openRun],
  );

  const handleNewRun = useCallback(() => {
    startTransition(() => {
      setFocusedCommandItemId(null);
      startNewRunDraft();
    });
  }, [startNewRunDraft]);

  const handleSelectItem = useCallback(
    (itemId: string) => {
      selectItem(itemId);
    },
    [selectItem],
  );

  const handleApprovePlan = useCallback(() => {
    if (!activeRunId) return;
    void setRunMode(activeRunId, { interaction_mode: "execute" });
  }, [activeRunId, setRunMode]);

  const handleOpenCommandOutput = useCallback((itemId: string) => {
    startTransition(() => {
      setFocusedCommandItemId(itemId);
      setDrawerOpen(true);
    });
  }, []);

  const handleInspectDiff = useCallback(
    (itemId: string) => {
      startTransition(() => {
        selectItem(itemId);
        setInspectorOpen(true);
        setInspectorTab("diff");
      });
    },
    [selectItem],
  );

  const handleToggleInspector = useCallback(() => {
    startTransition(() => {
      setInspectorOpen((prev) => !prev);
    });
  }, []);

  const handleToggleDrawer = useCallback(() => {
    startTransition(() => {
      setDrawerOpen((prev) => !prev);
    });
  }, []);

  const isActiveRunRunning = Boolean(activeRun && !isTerminalHarnessStatus(activeRun.status));
  const inputTokens = tokenBudget?.input_tokens ?? activeRun?.input_tokens ?? 0;
  const localWindow = tokenBudget?.local_context_window ?? 16384;

  return (
    <section
      aria-label="Harness Cockpit"
      data-testid="harness-view"
      className="flex h-full min-w-0 flex-col bg-[var(--bg)] text-[var(--text)]"
    >
      {/* Top Cockpit Header */}
      <header className="flex h-11 shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] bg-[var(--surface)] px-4">
        <div className="flex min-w-0 items-center gap-2">
          <h1 className="truncate text-sm font-semibold tracking-tight text-[var(--text)]">
            {activeRun ? activeRun.title || activeRun.goal || activeRun.run_id : "Harness Cockpit"}
          </h1>
          {activeRun && (
            <>
              <Badge variant={statusBadgeVariant(activeRun.status)} className="capitalize">
                {activeRun.status ?? "queued"}
              </Badge>
              <span className="hidden sm:inline font-mono text-[11px] text-[var(--text-subtle)]">
                Step {activeRun.steps_taken ?? 0}/{activeRun.max_steps ?? 12}
              </span>
              {activeRun.branch_name && (
                <span className="hidden md:inline-flex items-center gap-1 rounded border border-[var(--border)] bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--text-muted)]">
                  <GitBranch className="h-3 w-3" aria-hidden="true" />
                  <span>{activeRun.branch_name}</span>
                </span>
              )}
            </>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {activeRun && (
            <div className="hidden lg:flex items-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--bg-subtle)] px-2 py-1 text-[11px] text-[var(--text-muted)]">
              <Cpu className="h-3 w-3 text-[var(--ring)]" aria-hidden="true" />
              <span className="font-mono">{activeRun.provider_route || "local"}</span>
              <span aria-hidden="true">·</span>
              <span className="font-mono">
                {formatCompactTokens(inputTokens)}/{formatCompactTokens(localWindow)}
              </span>
            </div>
          )}

          {isActiveRunRunning && activeRunId && (
            <Button
              size="sm"
              variant="destructive"
              onClick={() => void cancelRun(activeRunId)}
              className="h-7 gap-1 px-2 text-xs"
            >
              <Square className="h-3 w-3 fill-current" aria-hidden="true" />
              Stop Run
            </Button>
          )}

          <Button
            size="sm"
            variant={drawerOpen ? "secondary" : "ghost"}
            onClick={handleToggleDrawer}
            aria-pressed={drawerOpen}
            aria-label="Toggle command output drawer"
            className="h-7 gap-1 px-2 text-xs"
          >
            <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Output</span>
          </Button>

          <Button
            size="sm"
            variant={inspectorOpen ? "secondary" : "ghost"}
            onClick={handleToggleInspector}
            aria-pressed={inspectorOpen}
            aria-label="Toggle inspector panel"
            className="h-7 gap-1 px-2 text-xs"
          >
            <PanelRight className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Inspector</span>
          </Button>
        </div>
      </header>

      {actionError && (
        <div
          role="alert"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-red-500/30 bg-red-500/10 px-4 py-1.5 text-xs text-[var(--danger)]"
        >
          <span className="truncate">{actionError}</span>
          <button
            type="button"
            onClick={clearActionError}
            aria-label="Dismiss harness error"
            className="rounded p-0.5 hover:bg-red-500/15 cursor-pointer"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* 3-Pane Body + Collapsible Bottom Drawer */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <RunsSidebar onSelectRun={handleSelectRun} onNewRun={handleNewRun} />

        <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
          <ExecutionTimeline
            onSelectItem={handleSelectItem}
            onApprovePlan={handleApprovePlan}
            onOpenCommandOutput={handleOpenCommandOutput}
            onInspectDiff={handleInspectDiff}
          />
          <CommandOutputDrawer
            open={drawerOpen}
            onToggle={handleToggleDrawer}
            focusedItemId={focusedCommandItemId}
          />
          <HarnessComposer />
        </div>

        {inspectorOpen && (
          <>
            <RightPanelResizeHandle width={inspectorWidth} onResize={setInspectorWidth} />
            <InspectorPanel
              activeTab={inspectorTab}
              onTabChange={setInspectorTab}
              width={inspectorWidth}
              onClose={handleToggleInspector}
            />
          </>
        )}
      </div>
    </section>
  );
}
