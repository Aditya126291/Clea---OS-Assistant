import { ArrowUp, X } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Button } from "@/components/ui/button";
import { CleaAvatarImg } from "@/components/ui/clea-avatar-img";
import { ApprovalCard } from "@/features/approvals/ApprovalCard";
import { MarkdownContent } from "@/features/chat/MarkdownContent";
import { ToolCallCard } from "@/features/chat/ToolCallCard";
import { useCleaStore } from "@/protocol/store";

function StreamingIndicator() {
  const [stillWorking, setStillWorking] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => {
      setStillWorking(true);
    }, 3000);
    return () => clearTimeout(timer);
  }, []);

  return (
    <span
      className="inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)]"
      aria-live="polite"
    >
      <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-[var(--accent)]" />
      {stillWorking ? "Still working…" : "Thinking…"}
    </span>
  );
}

export function QuickAskWindow() {
  const connectionState = useCleaStore((s) => s.connectionState);
  const messages = useCleaStore((s) => s.messages);
  const sending = useCleaStore((s) => s.sending);
  const sendMessage = useCleaStore((s) => s.sendMessage);
  const respondApproval = useCleaStore((s) => s.respondApproval);
  const newSession = useCleaStore((s) => s.newSession);

  const [prompt, setPrompt] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
    const unsub = window.cleaDesktop?.onQuickAskFocus?.(() => {
      void newSession();
      setPrompt("");
      inputRef.current?.focus();
    });
    return () => unsub?.();
  }, [newSession]);

  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        window.cleaDesktop?.closeQuickAsk?.();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const submit = () => {
    const trimmed = prompt.trim();
    if (!trimmed || sending || connectionState !== "connected") return;
    setPrompt("");
    void sendMessage(trimmed);
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit();
    }
  };

  const latestAssistant = [...messages].reverse().find((m) => m.role === "assistant");

  return (
    <main className="flex h-full w-full items-start p-2">
      <div className="clea-glass flex max-h-full w-full flex-col rounded-2xl p-3 shadow-2xl">
        <form
          className="flex items-center gap-2.5"
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
        >
          <CleaAvatarImg className="h-7 w-7 shrink-0 rounded-full overflow-hidden ring-[1.5px] ring-[var(--accent)]/75" />
          <input
            ref={inputRef}
            type="text"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={
              connectionState === "connected"
                ? "Quick ask Clea… (Esc to hide)"
                : "Daemon not running — run `clea daemon`"
            }
            aria-label="Quick ask Clea"
            disabled={connectionState !== "connected"}
            className="h-9 flex-1 bg-transparent px-1 text-sm text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
          />
          <Button
            type="submit"
            size="icon"
            disabled={!prompt.trim() || sending || connectionState !== "connected"}
            aria-label="Send quick ask"
            className="h-8 w-8 rounded-full"
          >
            <ArrowUp className="h-4 w-4" aria-hidden="true" />
          </Button>
          <Button
            type="button"
            size="icon"
            variant="ghost"
            onClick={() => window.cleaDesktop?.closeQuickAsk?.()}
            aria-label="Close quick ask"
            className="h-8 w-8 rounded-full"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </form>

        {latestAssistant && (
          <div className="mt-2.5 max-h-64 space-y-2 overflow-y-auto border-t border-[var(--glass-border)] pt-2.5">
            {latestAssistant.toolCalls.length > 0 && (
              <div data-testid="quick-ask-tool-calls" className="space-y-1.5">
                {latestAssistant.toolCalls.map((call) => (
                  <ToolCallCard key={call.callId} call={call} />
                ))}
              </div>
            )}
            {latestAssistant.approvals.map((approval) => (
              <ApprovalCard
                key={approval.approvalId}
                approval={approval}
                onRespond={(id, decision) => void respondApproval(id, decision)}
              />
            ))}
            {latestAssistant.content ? (
              <MarkdownContent content={latestAssistant.content} />
            ) : latestAssistant.streaming ? (
              <StreamingIndicator />
            ) : null}
            {latestAssistant.error && (
              <p className="text-xs text-[var(--danger)]">{latestAssistant.error}</p>
            )}
          </div>
        )}
      </div>
    </main>
  );
}
