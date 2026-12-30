import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { memo, useMemo } from "react";
import { Badge } from "@/components/ui/badge";
import { CollapsibleCard } from "@/components/ui/collapsible";
import type { ToolCallItem } from "@/protocol/types";

interface ToolCallCardProps {
  call: ToolCallItem;
}

function summarizeToolArguments(args: Record<string, unknown>): string | null {
  const candidate =
    (typeof args.app_name === "string" && args.app_name) ||
    (typeof args.url === "string" && args.url) ||
    (typeof args.path === "string" && args.path) ||
    (typeof args.query === "string" && args.query) ||
    (typeof args.action === "string" && args.action) ||
    (typeof args.target_description === "string" && args.target_description) ||
    null;
  if (!candidate) return null;
  const trimmed = candidate.trim();
  if (!trimmed) return null;
  return trimmed.length > 42 ? `${trimmed.slice(0, 40)}…` : trimmed;
}

export const ToolCallCard = memo(function ToolCallCard({ call }: ToolCallCardProps) {
  const formattedArgs = useMemo(() => JSON.stringify(call.arguments, null, 2), [call.arguments]);
  const argHint = useMemo(() => summarizeToolArguments(call.arguments), [call.arguments]);

  const statusIcon =
    call.status === "running" ? (
      <Loader2
        className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--accent)]"
        aria-hidden="true"
      />
    ) : call.status === "error" ? (
      <XCircle className="h-3.5 w-3.5 shrink-0 text-[var(--danger)]" aria-hidden="true" />
    ) : (
      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[var(--success)]" aria-hidden="true" />
    );

  const meta =
    call.status === "running"
      ? "working…"
      : call.durationMs !== undefined
        ? `${call.durationMs} ms`
        : undefined;

  return (
    <CollapsibleCard
      title={
        <span className="inline-flex min-w-0 items-center gap-2">
          {statusIcon}
          <span className="truncate font-mono text-[12px] text-[var(--text)]">{call.name}</span>
          {argHint && (
            <span className="hidden sm:inline truncate text-[12px] font-normal text-[var(--text-muted)]">
              · {argHint}
            </span>
          )}
        </span>
      }
      badge={
        <Badge
          data-testid="tool-call-risk-badge"
          data-risk-level={call.riskLevel}
          className="shrink-0 text-[10px] py-0"
          variant={
            call.riskLevel === "destructive"
              ? "danger"
              : call.riskLevel === "reversible"
                ? "warning"
                : "neutral"
          }
        >
          {call.riskLevel}
        </Badge>
      }
      meta={meta}
    >
      <div className="space-y-2.5">
        <div>
          <div className="mb-1 text-[11px] font-medium text-[var(--text-subtle)]">Arguments</div>
          <pre className="max-h-40 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 font-mono text-[11px] text-[var(--text-muted)]">
            {formattedArgs}
          </pre>
        </div>
        {call.output !== undefined && (
          <div>
            <div className="mb-1 text-[11px] font-medium text-[var(--text-subtle)]">
              {call.status === "error" ? "Error" : "Result"}
            </div>
            <pre className="max-h-52 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 font-mono text-[11px] text-[var(--text)]">
              {call.output}
            </pre>
          </div>
        )}
      </div>
    </CollapsibleCard>
  );
});
