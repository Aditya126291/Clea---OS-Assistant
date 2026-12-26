import { AlertCircle, ArrowUp, Cpu, Layers, Loader2, RefreshCw, Shield } from "lucide-react";
import { memo, useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  useHarnessActiveRunId,
  useHarnessRunItemIds,
  useHarnessStore,
} from "@/protocol/harnessStore";
import { TimelineItemRow } from "./TimelineItemRow";

export const TIMELINE_VIRTUALIZATION_THRESHOLD = 100;
export const TIMELINE_ESTIMATED_ROW_HEIGHT = 88;
export const TIMELINE_ROW_GAP_PX = 10;
export const TIMELINE_OVERSCAN_ROWS = 8;
const DEFAULT_VIEWPORT_HEIGHT_PX = 640;

interface MeasuredTimelineRowProps {
  itemId: string;
  isSelected: boolean;
  canApprovePlan: boolean;
  onMeasure: (itemId: string, height: number) => void;
  onSelectItem: (itemId: string) => void;
  onApprovePlan: () => void;
  onOpenCommandOutput: (itemId: string) => void;
  onInspectDiff: (itemId: string) => void;
}

const MeasuredTimelineRow = memo(function MeasuredTimelineRow({
  itemId,
  isSelected,
  canApprovePlan,
  onMeasure,
  onSelectItem,
  onApprovePlan,
  onOpenCommandOutput,
  onInspectDiff,
}: MeasuredTimelineRowProps) {
  const rowRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = rowRef.current;
    if (!node) return;
    const h = Math.round(node.getBoundingClientRect().height);
    if (h > 0) onMeasure(itemId, h);
  });
  return (
    <div ref={rowRef}>
      <TimelineItemRow
        itemId={itemId}
        isSelected={isSelected}
        canApprovePlan={canApprovePlan}
        onSelectItem={onSelectItem}
        onApprovePlan={onApprovePlan}
        onOpenCommandOutput={onOpenCommandOutput}
        onInspectDiff={onInspectDiff}
      />
    </div>
  );
});

export interface ExecutionTimelineProps {
  onSelectItem: (itemId: string) => void;
  onApprovePlan: () => void;
  onOpenCommandOutput: (itemId: string) => void;
  onInspectDiff: (itemId: string) => void;
}

export function ExecutionTimeline({
  onSelectItem,
  onApprovePlan,
  onOpenCommandOutput,
  onInspectDiff,
}: ExecutionTimelineProps) {
  const activeRunId = useHarnessActiveRunId();
  const itemIds = useHarnessRunItemIds(activeRunId);
  const selectedItemId = useHarnessStore((s) => s.selectedItemId);
  const runStatus = useHarnessStore((s) =>
    activeRunId ? s.runsById[activeRunId]?.status : undefined,
  );
  const runSnapshotLoading = useHarnessStore((s) => s.runSnapshotLoading);
  const runSnapshotError = useHarnessStore((s) => s.runSnapshotError);
  const hasOlder = useHarnessStore((s) =>
    activeRunId ? Boolean(s.hasOlderByRun[activeRunId]) : false,
  );
  const historyStatus = useHarnessStore((s) =>
    activeRunId ? (s.historyStatusByRun[activeRunId] ?? "idle") : "idle",
  );
  const historyError = useHarnessStore((s) =>
    activeRunId ? (s.historyErrorByRun[activeRunId] ?? null) : null,
  );
  const openRun = useHarnessStore((s) => s.openRun);
  const loadOlderHistory = useHarnessStore((s) => s.loadOlderHistory);

  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const prevScrollAnchorRef = useRef<{ runId: string; scrollHeight: number } | null>(null);
  const wasLoadingHistoryRef = useRef(false);
  const [measuredHeights, setMeasuredHeights] = useState<Record<string, number>>({});
  const [scrollState, setScrollState] = useState<{
    runId: string | null;
    scrollTop: number;
    viewportHeight: number;
  }>({
    runId: activeRunId,
    scrollTop: 0,
    viewportHeight: DEFAULT_VIEWPORT_HEIGHT_PX,
  });

  const isVirtualized = itemIds.length > TIMELINE_VIRTUALIZATION_THRESHOLD;
  const effectiveScrollTop = scrollState.runId === activeRunId ? scrollState.scrollTop : 0;

  const handleMeasureRow = useCallback((itemId: string, height: number) => {
    setMeasuredHeights((prev) => (prev[itemId] === height ? prev : { ...prev, [itemId]: height }));
  }, []);

  const virtualWindow = useMemo(() => {
    if (!isVirtualized) {
      return {
        startIdx: 0,
        endIdx: itemIds.length,
        topSpacerHeight: 0,
        bottomSpacerHeight: 0,
      };
    }
    const total = itemIds.length;
    const offsets = new Float64Array(total + 1);
    for (let i = 0; i < total; i += 1) {
      const measured = measuredHeights[itemIds[i]];
      const rowH =
        (measured && measured > 0 ? measured : TIMELINE_ESTIMATED_ROW_HEIGHT) + TIMELINE_ROW_GAP_PX;
      offsets[i + 1] = offsets[i] + rowH;
    }
    const totalHeight = offsets[total];
    const vpTop = Math.max(0, Math.min(effectiveScrollTop, Math.max(0, totalHeight - 1)));
    const vpBottom = vpTop + Math.max(120, scrollState.viewportHeight);

    let firstVisible = total - 1;
    let lo = 0;
    let hi = total - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (offsets[mid + 1] < vpTop) {
        lo = mid + 1;
      } else {
        firstVisible = mid;
        hi = mid - 1;
      }
    }
    let lastVisible = firstVisible;
    while (lastVisible < total && offsets[lastVisible] <= vpBottom) {
      lastVisible += 1;
    }
    const startIdx = Math.max(0, firstVisible - TIMELINE_OVERSCAN_ROWS);
    const endIdx = Math.min(
      total,
      Math.max(firstVisible + 1, lastVisible) + TIMELINE_OVERSCAN_ROWS,
    );
    const topSpacerHeight = Math.max(0, startIdx > 0 ? offsets[startIdx] - TIMELINE_ROW_GAP_PX : 0);
    const bottomSpacerHeight = Math.max(
      0,
      endIdx < total ? totalHeight - offsets[endIdx] - TIMELINE_ROW_GAP_PX : 0,
    );
    return {
      startIdx,
      endIdx,
      topSpacerHeight,
      bottomSpacerHeight,
    };
  }, [isVirtualized, itemIds, measuredHeights, effectiveScrollTop, scrollState.viewportHeight]);

  const handleLoadOlder = useCallback(() => {
    if (!activeRunId) return;
    const container = scrollContainerRef.current;
    if (container) {
      prevScrollAnchorRef.current = {
        runId: activeRunId,
        scrollHeight: container.scrollHeight,
      };
    }
    void loadOlderHistory(activeRunId);
  }, [activeRunId, loadOlderHistory]);

  useLayoutEffect(() => {
    const container = scrollContainerRef.current;
    if (container && isVirtualized && container.clientHeight > 0) {
      setScrollState((prev) =>
        prev.runId === activeRunId && prev.viewportHeight === container.clientHeight
          ? prev
          : {
              runId: activeRunId,
              scrollTop: prev.runId === activeRunId ? prev.scrollTop : 0,
              viewportHeight: container.clientHeight,
            },
      );
    }
  }, [activeRunId, isVirtualized]);

  useLayoutEffect(() => {
    const container = scrollContainerRef.current;
    const anchor = prevScrollAnchorRef.current;
    if (historyStatus === "loading") {
      wasLoadingHistoryRef.current = true;
      return;
    }
    if (historyStatus === "error" || (anchor && anchor.runId !== activeRunId)) {
      prevScrollAnchorRef.current = null;
      wasLoadingHistoryRef.current = false;
      return;
    }
    if (container && anchor && wasLoadingHistoryRef.current && historyStatus === "idle") {
      const delta = container.scrollHeight - anchor.scrollHeight;
      if (delta > 0) {
        container.scrollTop += delta;
        if (isVirtualized) {
          setScrollState((prev) => ({
            ...prev,
            runId: activeRunId,
            scrollTop: container.scrollTop,
          }));
        }
      }
      prevScrollAnchorRef.current = null;
      wasLoadingHistoryRef.current = false;
    }
  }, [activeRunId, itemIds.length, historyStatus, isVirtualized]);

  const handleScroll = useCallback(() => {
    const container = scrollContainerRef.current;
    if (!container) return;
    if (isVirtualized) {
      const nextTop = container.scrollTop;
      const nextHeight =
        container.clientHeight > 0 ? container.clientHeight : DEFAULT_VIEWPORT_HEIGHT_PX;
      setScrollState((prev) =>
        prev.runId === activeRunId &&
        prev.scrollTop === nextTop &&
        prev.viewportHeight === nextHeight
          ? prev
          : { runId: activeRunId, scrollTop: nextTop, viewportHeight: nextHeight },
      );
    }
    if (!activeRunId || !hasOlder || historyStatus !== "idle") return;
    if (container.scrollTop <= 48) {
      handleLoadOlder();
    }
  }, [activeRunId, hasOlder, historyStatus, handleLoadOlder, isVirtualized]);

  if (!activeRunId) {
    return (
      <div
        data-testid="harness-empty-state"
        className="flex min-h-0 flex-1 flex-col items-center justify-center overflow-y-auto px-6 py-12 text-center"
      >
        <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-2xl border border-[var(--border-strong)] bg-[var(--surface)] shadow-xs">
          <Layers className="h-5 w-5 text-[var(--text-muted)]" aria-hidden="true" />
        </div>
        <h2 className="text-base font-semibold tracking-tight text-[var(--text)]">
          Clea Execution Cockpit
        </h2>
        <p className="mt-1.5 max-w-md text-xs leading-relaxed text-[var(--text-subtle)]">
          Run structured multi-step desktop, browser, and workspace tasks with live DOM/UIA
          inspection, 4-tier permission policies, and local-first qwen3.5:4b planning.
        </p>
        <div className="mt-5 grid max-w-lg grid-cols-1 gap-2 sm:grid-cols-2 text-left">
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3">
            <div className="flex items-center gap-1.5 text-xs font-medium text-[var(--text)]">
              <Cpu className="h-3.5 w-3.5 text-[var(--ring)]" aria-hidden="true" />
              <span>Local-First Budget</span>
            </div>
            <p className="mt-1 text-[11px] text-[var(--text-subtle)]">
              Tracks live qwen3.5:4b 16K context utilization with deterministic cloud fallback.
            </p>
          </div>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3">
            <div className="flex items-center gap-1.5 text-xs font-medium text-[var(--text)]">
              <Shield className="h-3.5 w-3.5 text-[var(--success)]" aria-hidden="true" />
              <span>Verification-First</span>
            </div>
            <p className="mt-1 text-[11px] text-[var(--text-subtle)]">
              Inspect every b#/e#/o#/v# step, approve mutations inline, or steer mid-flight.
            </p>
          </div>
        </div>
      </div>
    );
  }

  if (runSnapshotLoading && itemIds.length === 0) {
    return (
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 px-6 py-12 text-xs text-[var(--text-subtle)]">
        <Loader2 className="h-5 w-5 animate-spin text-[var(--text-muted)]" aria-hidden="true" />
        <span>Loading run timeline…</span>
      </div>
    );
  }

  if (runSnapshotError && itemIds.length === 0) {
    return (
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 px-6 py-12 text-center">
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-red-500/35 bg-red-500/10 px-4 py-2.5 text-xs text-[var(--danger)]"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{runSnapshotError}</span>
        </div>
        <Button size="sm" variant="outline" onClick={() => void openRun(activeRunId)}>
          <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
          Retry
        </Button>
      </div>
    );
  }

  const canApprovePlan = runStatus === "awaiting_plan";

  const visibleItemIds = isVirtualized
    ? itemIds.slice(virtualWindow.startIdx, virtualWindow.endIdx)
    : itemIds;

  return (
    <div
      ref={scrollContainerRef}
      onScroll={handleScroll}
      aria-label="Execution timeline"
      data-testid="harness-execution-timeline"
      data-virtualized={isVirtualized ? "true" : "false"}
      data-total-count={itemIds.length}
      data-rendered-count={visibleItemIds.length}
      className="min-h-0 flex-1 overflow-y-auto px-5 py-4"
    >
      <div className="mx-auto max-w-3xl space-y-2.5">
        {(hasOlder || historyStatus === "error") && (
          <div
            data-testid="harness-history-pagination"
            data-history-status={historyStatus}
            className="flex flex-col items-center gap-2 pb-2"
          >
            {historyStatus === "error" ? (
              <div
                role="alert"
                className="flex items-center gap-2 rounded-lg border border-red-500/35 bg-red-500/10 px-3 py-1.5 text-xs text-[var(--danger)]"
              >
                <span>{historyError || "Failed to load earlier steps."}</span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleLoadOlder}
                  className="h-6 px-2 text-[11px]"
                >
                  Retry
                </Button>
              </div>
            ) : (
              <Button
                size="sm"
                variant="outline"
                disabled={historyStatus === "loading"}
                onClick={handleLoadOlder}
                className="h-7 gap-1.5 text-xs"
              >
                {historyStatus === "loading" ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                    Loading earlier steps…
                  </>
                ) : (
                  <>
                    <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
                    Load earlier steps
                  </>
                )}
              </Button>
            )}
          </div>
        )}

        {itemIds.length === 0 ? (
          <div className="rounded-lg border border-dashed border-[var(--border)] px-4 py-8 text-center text-xs text-[var(--text-subtle)]">
            Waiting for timeline events…
          </div>
        ) : isVirtualized ? (
          <div data-testid="harness-virtual-window" className="space-y-2.5">
            {virtualWindow.topSpacerHeight > 0 && (
              <div
                aria-hidden="true"
                data-testid="harness-virtual-spacer-top"
                style={{ height: `${virtualWindow.topSpacerHeight}px`, marginTop: 0 }}
              />
            )}
            {visibleItemIds.map((itemId) => (
              <MeasuredTimelineRow
                key={itemId}
                itemId={itemId}
                isSelected={selectedItemId === itemId}
                canApprovePlan={canApprovePlan}
                onMeasure={handleMeasureRow}
                onSelectItem={onSelectItem}
                onApprovePlan={onApprovePlan}
                onOpenCommandOutput={onOpenCommandOutput}
                onInspectDiff={onInspectDiff}
              />
            ))}
            {virtualWindow.bottomSpacerHeight > 0 && (
              <div
                aria-hidden="true"
                data-testid="harness-virtual-spacer-bottom"
                style={{ height: `${virtualWindow.bottomSpacerHeight}px` }}
              />
            )}
          </div>
        ) : (
          itemIds.map((itemId) => (
            <TimelineItemRow
              key={itemId}
              itemId={itemId}
              isSelected={selectedItemId === itemId}
              canApprovePlan={canApprovePlan}
              onSelectItem={onSelectItem}
              onApprovePlan={onApprovePlan}
              onOpenCommandOutput={onOpenCommandOutput}
              onInspectDiff={onInspectDiff}
            />
          ))
        )}
      </div>
    </div>
  );
}
