import { X } from "lucide-react";
import {
  startTransition,
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { useHarnessActiveProjectPath, useHarnessStore } from "@/protocol/harnessStore";
import type { HarnessAdapterId, HarnessAttachment } from "@/protocol/types";
import { HarnessSidebar } from "./HarnessSidebar";
import { HarnessWorkspace } from "./HarnessWorkspace";
import { InspectorPanel, type InspectorTab } from "./InspectorPanel";
import { NewAgentModal } from "./NewAgentModal";
import { VoiceCommanderPanel } from "./VoiceCommanderPanel";

export const MIN_COMMANDER_WIDTH = 320;
export const MAX_COMMANDER_WIDTH = 520;
export const DEFAULT_COMMANDER_WIDTH = 380;
const INSPECTOR_DRAWER_WIDTH = 360;

export interface RightPanelResizeHandleProps {
  width: number;
  onResize: (nextWidth: number) => void;
  minWidth?: number;
  maxWidth?: number;
  defaultWidth?: number;
  ariaLabel?: string;
}

export function RightPanelResizeHandle({
  width,
  onResize,
  minWidth = MIN_COMMANDER_WIDTH,
  maxWidth = MAX_COMMANDER_WIDTH,
  defaultWidth = DEFAULT_COMMANDER_WIDTH,
  ariaLabel = "Resize commander panel",
}: RightPanelResizeHandleProps) {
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
        maxWidth,
        Math.max(minWidth, dragStartRef.current.startWidth + delta),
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
      onResize(Math.min(maxWidth, width + 24));
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      onResize(Math.max(minWidth, width - 24));
    } else if (e.key === "Home") {
      e.preventDefault();
      onResize(minWidth);
    } else if (e.key === "End") {
      e.preventDefault();
      onResize(maxWidth);
    }
  };

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-orientation="vertical"
      aria-label={ariaLabel}
      aria-valuemin={minWidth}
      aria-valuemax={maxWidth}
      aria-valuenow={width}
      data-testid="right-panel-resize-handle"
      title="Drag or use arrow keys to resize panel (double-click to reset)"
      onPointerDown={handlePointerDown}
      onDoubleClick={() => onResize(defaultWidth)}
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

interface NewAgentPrefill {
  workspacePath?: string | null;
  goal?: string;
  adapter?: HarnessAdapterId;
  attachments?: HarnessAttachment[];
}

export function HarnessAppShell() {
  // Narrow subscriptions only — streaming into Agent Cards NEVER re-renders HarnessAppShell or Panel 3.
  const shellLoaded = useHarnessStore((s) => s.shellLoaded);
  const actionError = useHarnessStore((s) => s.actionError);
  const clearActionError = useHarnessStore((s) => s.clearActionError);
  const loadShellSnapshot = useHarnessStore((s) => s.loadShellSnapshot);
  const openRun = useHarnessStore((s) => s.openRun);
  const selectItem = useHarnessStore((s) => s.selectItem);
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setFocusedRunId = useHarnessStore((s) => s.setFocusedRunId);
  const createRun = useHarnessStore((s) => s.createRun);
  const activeProjectPath = useHarnessActiveProjectPath();

  const [commanderWidth, setCommanderWidth] = useState(DEFAULT_COMMANDER_WIDTH);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("context");
  const [newAgentOpen, setNewAgentOpen] = useState(false);
  const [newAgentPrefill, setNewAgentPrefill] = useState<NewAgentPrefill | undefined>(undefined);

  useEffect(() => {
    if (!shellLoaded) {
      void loadShellSnapshot();
    }
  }, [shellLoaded, loadShellSnapshot]);

  useEffect(() => {
    if (!inspectorOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setInspectorOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [inspectorOpen]);

  const handleToggleInspector = useCallback(() => {
    startTransition(() => {
      setInspectorOpen((prev) => !prev);
    });
  }, []);

  const handleInspectAgent = useCallback(
    (runId: string, tab?: InspectorTab, itemId?: string) => {
      startTransition(() => {
        void openRun(runId);
        if (itemId !== undefined) {
          selectItem(itemId);
        }
        if (tab) {
          setInspectorTab(tab);
        }
        setInspectorOpen(true);
      });
    },
    [openRun, selectItem],
  );

  const handleOpenNewAgent = useCallback((prefill?: NewAgentPrefill) => {
    setNewAgentPrefill(prefill);
    setNewAgentOpen(true);
  }, []);

  const handleFocusAgent = useCallback(
    (runId: string) => {
      startTransition(() => {
        setSelectedNav("workspace");
        setFocusedRunId(runId);
        void openRun(runId);
      });
    },
    [setSelectedNav, setFocusedRunId, openRun],
  );

  const handleSpawnWithAttachments = useCallback(
    (goal: string, attachments: HarnessAttachment[]) => {
      const trimmed = goal.trim();
      if (!trimmed) return;
      setSelectedNav("workspace");
      setFocusedRunId(null);
      void createRun({
        goal: trimmed,
        workspace_path: activeProjectPath,
        attachments,
      });
    },
    [activeProjectPath, createRun, setFocusedRunId, setSelectedNav],
  );

  return (
    <div
      data-testid="harness-app-shell"
      aria-label="Clea Harness Shell"
      className="flex h-full w-full overflow-hidden bg-[var(--bg)] text-[var(--text)]"
    >
      {/* Panel 1: Dedicated Harness Left Sidebar */}
      <HarnessSidebar />

      {/* Panel 2: Center Headless CLI Agent Grid + Slide-Over Inspector Drawer */}
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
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

        <HarnessWorkspace
          inspectorOpen={inspectorOpen}
          onToggleInspector={handleToggleInspector}
          onInspectAgent={handleInspectAgent}
          onOpenNewAgent={handleOpenNewAgent}
        />

        {/* Slide-over Inspector Drawer (closed by default) */}
        {inspectorOpen && (
          <div
            data-testid="harness-inspector-drawer"
            className="pointer-events-none absolute inset-0 z-30 flex justify-end"
          >
            <div
              aria-hidden="true"
              onClick={() => setInspectorOpen(false)}
              className="pointer-events-auto flex-1 bg-black/25"
            />
            <div className="pointer-events-auto h-full shadow-2xl">
              <InspectorPanel
                activeTab={inspectorTab}
                onTabChange={setInspectorTab}
                width={INSPECTOR_DRAWER_WIDTH}
                onClose={() => setInspectorOpen(false)}
              />
            </div>
          </div>
        )}
      </div>

      {/* Vertical Resize Handle between Panel 2 and Panel 3 */}
      <RightPanelResizeHandle width={commanderWidth} onResize={setCommanderWidth} />

      {/* Panel 3: Resizable Clea Voice + Chat Commander */}
      <VoiceCommanderPanel
        width={commanderWidth}
        activeWorkspacePath={activeProjectPath}
        onFocusAgent={handleFocusAgent}
        onSpawnWithAttachments={handleSpawnWithAttachments}
      />

      <NewAgentModal
        open={newAgentOpen}
        onOpenChange={setNewAgentOpen}
        initialWorkspacePath={newAgentPrefill?.workspacePath}
        initialGoal={newAgentPrefill?.goal}
        initialAdapter={newAgentPrefill?.adapter}
        initialAttachments={newAgentPrefill?.attachments}
      />
    </div>
  );
}
