import {
  AlertCircle,
  ArrowUpRight,
  CheckCircle2,
  Loader2,
  Mic,
  Terminal,
  Volume2,
  Wrench,
} from "lucide-react";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { CleaAvatarImg } from "@/components/ui/clea-avatar-img";
import { ApprovalCard } from "@/features/approvals/ApprovalCard";
import { MarkdownContent } from "@/features/chat/MarkdownContent";
import { cn } from "@/lib/utils";
import type { ApprovalDecision, ChatMessage, ToolCallItem, TranscriptData } from "@/protocol/types";

export interface CommanderFeedProps {
  messages: ChatMessage[];
  voiceTranscripts: TranscriptData[];
  onFocusAgent: (runId: string) => void;
  onRespondApproval?: (approvalId: string, decision: ApprovalDecision) => void;
}

const HARNESS_AGENT_TOOLS = new Set([
  "harness_spawn_agent",
  "harness_message_agent",
  "harness_read_agent",
  "harness_stop_agent",
]);

interface AgentActionMeta {
  toolName: string;
  verb: string;
  runId: string | null;
  label: string;
  status: ToolCallItem["status"];
}

function normalizeToolName(name: string): string {
  return name.trim().toLowerCase().replace(/\./g, "_");
}

function isHarnessAgentTool(name: string): boolean {
  return HARNESS_AGENT_TOOLS.has(normalizeToolName(name));
}

function readStringField(
  obj: Record<string, unknown> | undefined | null,
  ...keys: string[]
): string | null {
  if (!obj) return null;
  for (const key of keys) {
    const val = obj[key];
    if (typeof val === "string" && val.trim().length > 0) {
      return val.trim();
    }
  }
  return null;
}

function parseJsonObject(raw: string | undefined): Record<string, unknown> | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith("{")) return null;
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    // Fallback to regex extraction below
  }
  return null;
}

function extractAgentActionMeta(call: ToolCallItem): AgentActionMeta {
  const normalized = normalizeToolName(call.name);
  const parsedOutput = parseJsonObject(call.output);
  const nestedRun =
    parsedOutput?.run && typeof parsedOutput.run === "object" && !Array.isArray(parsedOutput.run)
      ? (parsedOutput.run as Record<string, unknown>)
      : null;

  let runId =
    readStringField(parsedOutput, "run_id", "id") ??
    readStringField(nestedRun, "run_id", "id") ??
    readStringField(call.arguments, "run_id", "id");

  if (!runId && call.output) {
    const match = call.output.match(/["']?run_id["']?\s*[:=]\s*["']?([A-Za-z0-9_.-]+)["']?/i);
    if (match?.[1]) {
      runId = match[1];
    }
  }

  const rawLabel =
    readStringField(parsedOutput, "title", "name", "agent_name", "adapter") ??
    readStringField(nestedRun, "title", "name", "adapter") ??
    readStringField(call.arguments, "title", "name", "agent_name", "adapter") ??
    (runId ? runId.slice(0, 12) : "agent");

  let verb: string;
  switch (normalized) {
    case "harness_spawn_agent":
      verb =
        call.status === "running"
          ? "Starting"
          : call.status === "error"
            ? "Start failed"
            : "Spawned";
      break;
    case "harness_message_agent":
      verb =
        call.status === "running"
          ? "Messaging"
          : call.status === "error"
            ? "Message failed"
            : "Messaged";
      break;
    case "harness_read_agent":
      verb =
        call.status === "running"
          ? "Reading"
          : call.status === "error"
            ? "Read failed"
            : "Inspected";
      break;
    case "harness_stop_agent":
      verb =
        call.status === "running"
          ? "Stopping"
          : call.status === "error"
            ? "Stop failed"
            : "Stopped";
      break;
    default:
      verb = call.name;
      break;
  }

  return {
    toolName: normalized,
    verb,
    runId,
    label: rawLabel,
    status: call.status,
  };
}

function formatShortTime(isoStr?: string | null): string {
  if (!isoStr) return "";
  try {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch {
    return "";
  }
}

const AgentActionPill = memo(function AgentActionPill({
  call,
  onFocusAgent,
}: {
  call: ToolCallItem;
  onFocusAgent: (runId: string) => void;
}) {
  const meta = useMemo(() => extractAgentActionMeta(call), [call]);
  const icon =
    meta.status === "running" ? (
      <Loader2 className="h-3 w-3 shrink-0 animate-spin text-[var(--accent)]" aria-hidden="true" />
    ) : meta.status === "error" ? (
      <AlertCircle className="h-3 w-3 shrink-0 text-[var(--danger)]" aria-hidden="true" />
    ) : (
      <Terminal className="h-3 w-3 shrink-0 text-[var(--success)]" aria-hidden="true" />
    );

  if (meta.runId) {
    const targetRunId = meta.runId;
    return (
      <button
        type="button"
        data-testid={`commander-agent-pill-${targetRunId}`}
        data-tool-name={meta.toolName}
        onClick={() => onFocusAgent(targetRunId)}
        title={`Open ${meta.label}`}
        className="inline-flex max-w-full items-center gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface-elevated)] px-2.5 py-1 text-[11px] text-[var(--text)] transition-colors hover:border-[var(--accent-border)] hover:bg-[var(--accent-soft)] cursor-pointer"
      >
        {icon}
        <span className="shrink-0 font-medium">{meta.verb}</span>
        <span className="max-w-[150px] truncate text-[var(--text-muted)]">{meta.label}</span>
        <ArrowUpRight className="h-3 w-3 shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
      </button>
    );
  }

  return (
    <span
      data-tool-name={meta.toolName}
      className="inline-flex max-w-full items-center gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--bg-subtle)] px-2.5 py-1 text-[11px] text-[var(--text-muted)]"
    >
      {icon}
      <span className="shrink-0 font-medium text-[var(--text)]">{meta.verb}</span>
      <span className="max-w-[150px] truncate">{meta.label}</span>
    </span>
  );
});

const CompactToolChip = memo(function CompactToolChip({ call }: { call: ToolCallItem }) {
  return (
    <span className="inline-flex items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[10px] text-[var(--text-subtle)]">
      {call.status === "running" ? (
        <Loader2 className="h-2.5 w-2.5 animate-spin text-[var(--accent)]" aria-hidden="true" />
      ) : call.status === "error" ? (
        <AlertCircle className="h-2.5 w-2.5 text-[var(--danger)]" aria-hidden="true" />
      ) : (
        <CheckCircle2 className="h-2.5 w-2.5 text-[var(--success)]" aria-hidden="true" />
      )}
      <Wrench className="h-2.5 w-2.5 opacity-60" aria-hidden="true" />
      <span className="max-w-[140px] truncate font-mono">{call.name}</span>
    </span>
  );
});

const ChatFeedRow = memo(function ChatFeedRow({
  msg,
  onFocusAgent,
  onRespondApproval,
}: {
  msg: ChatMessage;
  onFocusAgent: (runId: string) => void;
  onRespondApproval?: (approvalId: string, decision: ApprovalDecision) => void;
}) {
  if (msg.role === "user") {
    return (
      <div data-testid={`commander-chat-row-${msg.id}`} className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl border border-[var(--border)] bg-[var(--surface-elevated)] px-3.5 py-2 text-xs leading-relaxed text-[var(--text)]">
          <p className="whitespace-pre-wrap break-words">{msg.content}</p>
        </div>
      </div>
    );
  }

  const agentCalls = msg.toolCalls.filter((tc) => isHarnessAgentTool(tc.name));
  const otherCalls = msg.toolCalls.filter((tc) => !isHarnessAgentTool(tc.name));

  return (
    <div data-testid={`commander-chat-row-${msg.id}`} className="flex items-start gap-2.5">
      <CleaAvatarImg className="mt-0.5 h-6 w-6 shrink-0 rounded-full overflow-hidden ring-1 ring-[var(--accent)]/60" />

      <div className="min-w-0 flex-1 space-y-2">
        {msg.content ? (
          <div className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-3.5 py-2.5 [&_div.clea-markdown]:text-xs [&_div.clea-markdown]:leading-relaxed">
            <MarkdownContent content={msg.content} />
          </div>
        ) : msg.streaming ? (
          <div
            className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs text-[var(--text-subtle)]"
            aria-live="polite"
          >
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[var(--accent)]" />
            <span>Thinking…</span>
          </div>
        ) : null}

        {agentCalls.length > 0 && (
          <div className="flex flex-wrap gap-1.5" data-testid="commander-agent-pills">
            {agentCalls.map((call) => (
              <AgentActionPill key={call.callId} call={call} onFocusAgent={onFocusAgent} />
            ))}
          </div>
        )}

        {otherCalls.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {otherCalls.map((call) => (
              <CompactToolChip key={call.callId} call={call} />
            ))}
          </div>
        )}

        {msg.approvals.length > 0 && (
          <div className="space-y-1.5" data-testid="commander-inline-approvals">
            {msg.approvals.map((approval) => (
              <ApprovalCard
                key={approval.approvalId}
                approval={approval}
                onRespond={(approvalId, decision) => {
                  onRespondApproval?.(approvalId, decision);
                }}
              />
            ))}
          </div>
        )}

        {msg.error && (
          <div
            role="alert"
            className="rounded-xl border border-red-500/35 bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]"
          >
            {msg.error}
          </div>
        )}
      </div>
    </div>
  );
});

const VoiceFeedRow = memo(function VoiceFeedRow({
  entry,
  rowKey,
}: {
  entry: TranscriptData;
  rowKey: string;
}) {
  const isUser = entry.role === "user";
  const isPartial = entry.final === false;
  const timeLabel = formatShortTime(entry.timestamp);

  if (isUser) {
    return (
      <div data-testid={`commander-voice-row-${rowKey}`} className="flex flex-col items-end gap-1">
        <div className="flex items-center gap-1 text-[10px] text-[var(--text-subtle)]">
          <Mic className="h-2.5 w-2.5" aria-hidden="true" />
          <span>You</span>
          {timeLabel && <span>· {timeLabel}</span>}
        </div>
        <div
          className={cn(
            "max-w-[85%] rounded-2xl border border-[var(--border)] bg-[var(--surface-elevated)] px-3.5 py-2 text-xs leading-relaxed text-[var(--text)]",
            isPartial && "italic opacity-80",
          )}
        >
          <p className="whitespace-pre-wrap break-words">{entry.text}</p>
        </div>
      </div>
    );
  }

  return (
    <div data-testid={`commander-voice-row-${rowKey}`} className="flex items-start gap-2.5">
      <CleaAvatarImg className="mt-0.5 h-6 w-6 shrink-0 rounded-full overflow-hidden ring-1 ring-[var(--accent)]/60" />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-center gap-1 text-[10px] text-[var(--text-subtle)]">
          <Volume2 className="h-2.5 w-2.5" aria-hidden="true" />
          <span>Voice</span>
          {timeLabel && <span>· {timeLabel}</span>}
        </div>
        <div
          className={cn(
            "rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-3.5 py-2 text-xs leading-relaxed text-[var(--text)]",
            isPartial && "italic opacity-80",
          )}
        >
          <p className="whitespace-pre-wrap break-words">{entry.text}</p>
        </div>
      </div>
    </div>
  );
});

interface VoiceFeedItem {
  key: string;
  entry: TranscriptData;
}

type UnifiedFeedItem =
  | { kind: "chat"; key: string; msg: ChatMessage }
  | { kind: "voice"; key: string; entry: TranscriptData };

function normalizeVoiceTranscripts(voiceTranscripts: TranscriptData[]): VoiceFeedItem[] {
  const result: VoiceFeedItem[] = [];
  for (let i = 0; i < voiceTranscripts.length; i += 1) {
    const current = voiceTranscripts[i];
    if (!current.text || !current.text.trim()) continue;
    const next = voiceTranscripts[i + 1];
    // Collapse superseded intermediate partial transcripts for the same speaker/call.
    if (
      current.final === false &&
      next &&
      next.role === current.role &&
      (next.call_id ?? "") === (current.call_id ?? "")
    ) {
      continue;
    }
    const key = `voice-${current.call_id ?? "live"}-${i}-${current.role}`;
    result.push({ key, entry: current });
  }
  return result;
}

interface OrderTrackerState {
  nextSeq: number;
  orderByKey: Record<string, number>;
}

export const CommanderFeed = memo(function CommanderFeed({
  messages,
  voiceTranscripts,
  onFocusAgent,
  onRespondApproval,
}: CommanderFeedProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  const normalizedVoice = useMemo(
    () => normalizeVoiceTranscripts(voiceTranscripts),
    [voiceTranscripts],
  );

  const [orderTracker, setOrderTracker] = useState<OrderTrackerState>(() => {
    const initial: Record<string, number> = {};
    let seq = 1;
    for (const msg of messages) {
      initial[`chat:${msg.id}`] = seq++;
    }
    for (const v of normalizedVoice) {
      initial[`voice:${v.key}`] = seq++;
    }
    return { nextSeq: seq, orderByKey: initial };
  });

  // Record arrival order for newly appearing chat messages or voice transcripts during render.
  const missingKeys: string[] = [];
  for (const msg of messages) {
    const k = `chat:${msg.id}`;
    if (orderTracker.orderByKey[k] === undefined) {
      missingKeys.push(k);
    }
  }
  for (const v of normalizedVoice) {
    const k = `voice:${v.key}`;
    if (orderTracker.orderByKey[k] === undefined) {
      missingKeys.push(k);
    }
  }
  if (missingKeys.length > 0) {
    const nextMap = { ...orderTracker.orderByKey };
    let seq = orderTracker.nextSeq;
    for (const k of missingKeys) {
      nextMap[k] = seq++;
    }
    setOrderTracker({ nextSeq: seq, orderByKey: nextMap });
  }

  const unifiedItems = useMemo<UnifiedFeedItem[]>(() => {
    const combined: Array<{ order: number; item: UnifiedFeedItem }> = [];
    let fallbackSeq = orderTracker.nextSeq;

    for (const msg of messages) {
      const k = `chat:${msg.id}`;
      const order = orderTracker.orderByKey[k] ?? fallbackSeq++;
      combined.push({ order, item: { kind: "chat", key: k, msg } });
    }
    for (const v of normalizedVoice) {
      const k = `voice:${v.key}`;
      const order = orderTracker.orderByKey[k] ?? fallbackSeq++;
      combined.push({ order, item: { kind: "voice", key: k, entry: v.entry } });
    }

    combined.sort((a, b) => a.order - b.order);
    return combined.map((c) => c.item);
  }, [messages, normalizedVoice, orderTracker]);

  const lastMessageContent = messages[messages.length - 1]?.content ?? "";
  const totalApprovalsCount = useMemo(
    () => messages.reduce((sum, m) => sum + m.approvals.length, 0),
    [messages],
  );
  const lastVoiceText = normalizedVoice[normalizedVoice.length - 1]?.entry.text ?? "";

  useEffect(() => {
    if (typeof bottomRef.current?.scrollIntoView === "function") {
      bottomRef.current.scrollIntoView({ behavior: "auto" });
    }
  }, [unifiedItems.length, lastMessageContent, totalApprovalsCount, lastVoiceText]);

  if (unifiedItems.length === 0) {
    return (
      <div
        data-testid="commander-feed-empty"
        className="flex flex-1 flex-col items-center justify-center px-6 py-8 text-center"
      >
        <div className="clea-sunset-ring mb-3.5 rounded-full p-[2px]">
          <CleaAvatarImg className="h-12 w-12 rounded-full overflow-hidden bg-[var(--bg)]" />
        </div>
        <p className="text-sm font-medium text-[var(--text)]">Clea is ready</p>
        <p className="mt-1.5 max-w-[230px] text-xs leading-relaxed text-[var(--text-muted)]">
          Hold to talk, press <span className="font-mono text-[11px]">Alt+Space</span>, or type
          below to start and guide agents.
        </p>
      </div>
    );
  }

  return (
    <div
      data-testid="commander-feed"
      className="flex-1 space-y-3.5 overflow-y-auto px-4 py-4"
      aria-label="Commander conversation feed"
    >
      {unifiedItems.map((item) =>
        item.kind === "chat" ? (
          <ChatFeedRow
            key={item.key}
            msg={item.msg}
            onFocusAgent={onFocusAgent}
            onRespondApproval={onRespondApproval}
          />
        ) : (
          <VoiceFeedRow key={item.key} entry={item.entry} rowKey={item.key} />
        ),
      )}
      <div ref={bottomRef} />
    </div>
  );
});
