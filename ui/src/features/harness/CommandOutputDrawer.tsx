import { ChevronDown, ChevronUp, Terminal, Trash2 } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  useHarnessActiveRunId,
  useHarnessRunItemIds,
  useHarnessStore,
} from "@/protocol/harnessStore";

export interface CommandOutputDrawerProps {
  open: boolean;
  onToggle: () => void;
  focusedItemId: string | null;
}

export function CommandOutputDrawer({ open, onToggle, focusedItemId }: CommandOutputDrawerProps) {
  const activeRunId = useHarnessActiveRunId();
  const activeRunItemIds = useHarnessRunItemIds(activeRunId);
  const commandChunksByItem = useHarnessStore((s) => s.commandChunksByItem);
  const focusedTimelineItem = useHarnessStore((s) =>
    focusedItemId ? s.itemsById[focusedItemId] : undefined,
  );
  const clearCommandOutput = useHarnessStore((s) => s.clearCommandOutput);
  const outputEndRef = useRef<HTMLDivElement>(null);
  const [manualSelection, setManualSelection] = useState<{
    forRunId: string | null;
    forFocusedId: string | null;
    itemId: string;
  } | null>(null);

  const runBuffers = useMemo(() => {
    if (!activeRunId) return [];
    return Object.values(commandChunksByItem).filter((buf) => buf.runId === activeRunId);
  }, [activeRunId, commandChunksByItem]);

  const focusedBelongsToActiveRun = Boolean(
    focusedItemId && activeRunId && activeRunItemIds.includes(focusedItemId),
  );

  const activeBuffer = useMemo(() => {
    if (
      manualSelection &&
      manualSelection.forRunId === activeRunId &&
      manualSelection.forFocusedId === focusedItemId &&
      commandChunksByItem[manualSelection.itemId]?.runId === activeRunId
    ) {
      return commandChunksByItem[manualSelection.itemId];
    }
    if (focusedItemId && commandChunksByItem[focusedItemId]?.runId === activeRunId) {
      return commandChunksByItem[focusedItemId];
    }
    // If user explicitly focused a completed command item that has a persisted tail, do not show an unrelated buffer.
    if (focusedBelongsToActiveRun && focusedTimelineItem?.kind === "command") {
      return undefined;
    }
    return runBuffers.length > 0 ? runBuffers[runBuffers.length - 1] : undefined;
  }, [
    manualSelection,
    focusedItemId,
    commandChunksByItem,
    activeRunId,
    focusedBelongsToActiveRun,
    focusedTimelineItem?.kind,
    runBuffers,
  ]);

  const persistedTail =
    !activeBuffer &&
    focusedBelongsToActiveRun &&
    focusedTimelineItem?.kind === "command" &&
    focusedTimelineItem.text
      ? {
          itemId: focusedTimelineItem.item_id,
          text: focusedTimelineItem.text,
          truncated: Boolean(
            focusedTimelineItem.result &&
            typeof focusedTimelineItem.result === "object" &&
            (focusedTimelineItem.result as Record<string, unknown>).truncated,
          ),
        }
      : null;

  const chunkCount = activeBuffer?.chunks.length ?? 0;

  useEffect(() => {
    if (open && chunkCount > 0 && typeof outputEndRef.current?.scrollIntoView === "function") {
      outputEndRef.current.scrollIntoView({ behavior: "auto" });
    }
  }, [open, chunkCount]);

  return (
    <section
      aria-label="Command output"
      data-testid="harness-command-drawer"
      className="shrink-0 border-t border-[var(--border)] bg-[var(--bg-subtle)]"
    >
      <div className="flex h-8 items-center justify-between gap-2 px-3">
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={open}
          className="flex items-center gap-2 text-xs font-medium text-[var(--text-muted)] hover:text-[var(--text)] cursor-pointer"
        >
          {open ? (
            <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
          ) : (
            <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
          )}
          <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
          <span>Command Output</span>
          {(activeBuffer || persistedTail) && (
            <Badge variant="neutral" className="px-1.5 py-0 text-[10px] font-mono">
              {activeBuffer?.itemId ?? persistedTail?.itemId}
            </Badge>
          )}
          {chunkCount > 0 && (
            <Badge variant="neutral" className="px-1.5 py-0 text-[10px] font-mono">
              {chunkCount} chunks
            </Badge>
          )}
          {persistedTail && (
            <Badge variant="neutral" className="px-1.5 py-0 text-[10px]">
              persisted tail
            </Badge>
          )}
          {(activeBuffer?.truncated || persistedTail?.truncated) && (
            <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
              ring buffer trimmed
            </Badge>
          )}
        </button>

        <div className="flex items-center gap-1.5">
          {open && runBuffers.length > 1 && (
            <div className="flex items-center gap-1" role="tablist" aria-label="Command buffers">
              {runBuffers.map((buf) => {
                const isActive = buf.itemId === activeBuffer?.itemId;
                return (
                  <button
                    key={buf.itemId}
                    type="button"
                    role="tab"
                    aria-selected={isActive}
                    onClick={() =>
                      setManualSelection({
                        forRunId: activeRunId,
                        forFocusedId: focusedItemId,
                        itemId: buf.itemId,
                      })
                    }
                    className={cn(
                      "rounded px-1.5 py-0.5 font-mono text-[10px] transition-colors cursor-pointer",
                      isActive
                        ? "bg-[var(--surface)] text-[var(--text)] border border-[var(--border)]"
                        : "text-[var(--text-subtle)] hover:text-[var(--text)]",
                    )}
                  >
                    {buf.itemId}
                  </button>
                );
              })}
            </div>
          )}
          {activeBuffer && open && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setManualSelection(null);
                clearCommandOutput(activeBuffer.itemId);
              }}
              aria-label="Clear command output"
              className="h-6 gap-1 px-2 text-[11px]"
            >
              <Trash2 className="h-3 w-3" aria-hidden="true" />
              Clear
            </Button>
          )}
        </div>
      </div>

      {open && (
        <div
          data-testid="harness-command-output-body"
          className="h-44 overflow-y-auto border-t border-[var(--border)] bg-[var(--bg)] px-3 py-2 font-mono text-[11px] leading-relaxed"
        >
          {!activeBuffer || activeBuffer.chunks.length === 0 ? (
            persistedTail ? (
              <pre className="m-0 whitespace-pre-wrap break-words text-[var(--text)]">
                {persistedTail.text}
                <div ref={outputEndRef} />
              </pre>
            ) : (
              <div className="flex h-full items-center justify-center text-[var(--text-subtle)]">
                No live command output for this run.
              </div>
            )
          ) : (
            <pre className="m-0 whitespace-pre-wrap break-words">
              {activeBuffer.chunks.map((entry, idx) => (
                <span
                  key={idx}
                  className={cn(
                    entry.stream === "stderr" ? "text-[var(--danger)]" : "text-[var(--text)]",
                  )}
                >
                  {entry.chunk}
                </span>
              ))}
              <div ref={outputEndRef} />
            </pre>
          )}
        </div>
      )}
    </section>
  );
}
