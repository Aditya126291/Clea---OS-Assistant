import { ChevronDown, ChevronUp, Terminal, Trash2 } from "lucide-react";
import { useEffect, useMemo, useRef } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useHarnessActiveRunId, useHarnessStore } from "@/protocol/harnessStore";

export interface CommandOutputDrawerProps {
  open: boolean;
  onToggle: () => void;
  focusedItemId: string | null;
}

export function CommandOutputDrawer({ open, onToggle, focusedItemId }: CommandOutputDrawerProps) {
  const activeRunId = useHarnessActiveRunId();
  const commandChunksByItem = useHarnessStore((s) => s.commandChunksByItem);
  const clearCommandOutput = useHarnessStore((s) => s.clearCommandOutput);
  const outputEndRef = useRef<HTMLDivElement>(null);

  const runBuffers = useMemo(() => {
    if (!activeRunId) return [];
    return Object.values(commandChunksByItem).filter((buf) => buf.runId === activeRunId);
  }, [activeRunId, commandChunksByItem]);

  const activeBuffer = useMemo(() => {
    if (focusedItemId && commandChunksByItem[focusedItemId]) {
      return commandChunksByItem[focusedItemId];
    }
    return runBuffers.length > 0 ? runBuffers[runBuffers.length - 1] : undefined;
  }, [focusedItemId, commandChunksByItem, runBuffers]);

  const chunkCount = activeBuffer?.chunks.length ?? 0;

  useEffect(() => {
    if (open && chunkCount > 0) {
      outputEndRef.current?.scrollIntoView({ behavior: "auto" });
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
          {activeBuffer && (
            <Badge variant="neutral" className="px-1.5 py-0 text-[10px] font-mono">
              {activeBuffer.itemId}
            </Badge>
          )}
          {chunkCount > 0 && (
            <Badge variant="neutral" className="px-1.5 py-0 text-[10px] font-mono">
              {chunkCount} chunks
            </Badge>
          )}
          {activeBuffer?.truncated && (
            <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
              ring buffer trimmed
            </Badge>
          )}
        </button>

        {activeBuffer && open && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => clearCommandOutput(activeBuffer.itemId)}
            aria-label="Clear command output"
            className="h-6 gap-1 px-2 text-[11px]"
          >
            <Trash2 className="h-3 w-3" aria-hidden="true" />
            Clear
          </Button>
        )}
      </div>

      {open && (
        <div
          data-testid="harness-command-output-body"
          className="h-44 overflow-y-auto border-t border-[var(--border)] bg-[var(--bg)] px-3 py-2 font-mono text-[11px] leading-relaxed"
        >
          {!activeBuffer || activeBuffer.chunks.length === 0 ? (
            <div className="flex h-full items-center justify-center text-[var(--text-subtle)]">
              No live command output for this run.
            </div>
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
