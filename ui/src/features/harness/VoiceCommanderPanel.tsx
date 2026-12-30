import { ArrowUp, Folder, Mic, Paperclip, ShieldAlert, Trash2 } from "lucide-react";
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type KeyboardEvent,
} from "react";
import { Button } from "@/components/ui/button";
import { CleaAvatarImg } from "@/components/ui/clea-avatar-img";
import { cn } from "@/lib/utils";
import { useCleaStore } from "@/protocol/store";
import type { ApprovalDecision, ChatImageAttachment, HarnessAttachment } from "@/protocol/types";
import {
  AttachmentDropzone,
  type AttachmentDropzoneHandle,
  type CommanderAttachment,
} from "./AttachmentDropzone";
import { CommanderFeed } from "./CommanderFeed";
import { usePushToTalk, type VoiceDisplayState } from "./usePushToTalk";

export interface VoiceCommanderPanelProps {
  width: number;
  activeWorkspacePath: string | null;
  onFocusAgent: (runId: string) => void;
  onSpawnWithAttachments?: (goal: string, attachments: HarnessAttachment[]) => void;
}

const MAX_PROMPT_PREVIEW_CHARS = 12_288;

function statusDotClass(state: VoiceDisplayState): string {
  switch (state) {
    case "Listening":
      return "bg-[var(--success)] animate-pulse";
    case "Thinking":
    case "Connecting":
      return "bg-[var(--accent)] animate-pulse";
    case "Speaking":
      return "bg-[var(--warning)] animate-pulse";
    case "Error":
      return "bg-[var(--danger)]";
    case "Ready":
    default:
      return "bg-[var(--text-subtle)]";
  }
}

function orbAnimClass(state: VoiceDisplayState, active: boolean): string {
  if (state === "Listening") return "clea-orb-listening";
  if (state === "Thinking" || state === "Connecting") return "clea-orb-thinking";
  if (state === "Speaking") return "clea-orb-speaking";
  return active ? "clea-orb-listening" : "";
}

function workspaceBasename(workspacePath: string): string {
  const normalized = workspacePath.replace(/[\\/]+$/, "");
  const parts = normalized.split(/[\\/]/);
  return parts[parts.length - 1] || workspacePath;
}

function buildCommanderPayload(
  rawText: string,
  attachments: CommanderAttachment[],
): { prompt: string; image?: ChatImageAttachment } {
  const trimmed = rawText.trim();
  const sections: string[] = [];

  const firstImage = attachments.find((item) => Boolean(item.imageData))?.imageData;
  const fileItems = attachments.filter((item) => !item.imageData || item.imageData !== firstImage);

  if (trimmed) {
    sections.push(trimmed);
  } else if (attachments.length > 0) {
    sections.push(
      firstImage && fileItems.length === 0
        ? "Please inspect this image."
        : "Please inspect the attached files.",
    );
  }

  if (fileItems.length > 0) {
    const lines: string[] = ["[Attached files]"];
    for (const item of fileItems) {
      const { name, path, mime_type, size_bytes, content_preview } = item.attachment;
      const meta: string[] = [mime_type || "text/plain"];
      if (typeof size_bytes === "number" && size_bytes > 0) {
        meta.push(`${size_bytes} bytes`);
      }
      if (path) {
        meta.push(`path: ${path}`);
      }
      lines.push(`- ${name} (${meta.join(", ")})`);
      if (content_preview) {
        const bounded =
          content_preview.length > MAX_PROMPT_PREVIEW_CHARS
            ? `${content_preview.slice(0, MAX_PROMPT_PREVIEW_CHARS)}\n... (truncated)`
            : content_preview;
        lines.push("```");
        lines.push(bounded);
        lines.push("```");
      }
    }
    sections.push(lines.join("\n"));
  }

  if (firstImage) {
    const dims =
      firstImage.width && firstImage.height ? ` · ${firstImage.width}×${firstImage.height}` : "";
    sections.push(`[Attached image: ${firstImage.name ?? "image.png"}${dims}]`);
  }

  return {
    prompt: sections.join("\n\n"),
    image: firstImage,
  };
}

export const VoiceCommanderPanel = memo(function VoiceCommanderPanel({
  width,
  activeWorkspacePath,
  onFocusAgent,
  onSpawnWithAttachments,
}: VoiceCommanderPanelProps) {
  // Strict render isolation: ONLY narrow useCleaStore slices; NEVER subscribe to useHarnessStore.
  const voiceTranscripts = useCleaStore((s) => s.voiceTranscripts);
  const messages = useCleaStore((s) => s.messages);
  const sending = useCleaStore((s) => s.sending);
  const sendMessage = useCleaStore((s) => s.sendMessage);
  const respondApproval = useCleaStore((s) => s.respondApproval);
  const sessionId = useCleaStore((s) => s.sessionId);
  const newSession = useCleaStore((s) => s.newSession);

  const pendingApprovalCount = useMemo(
    () =>
      messages.reduce(
        (count, msg) => count + msg.approvals.filter((a) => a.status === "pending").length,
        0,
      ),
    [messages],
  );

  const handleRespondApproval = useCallback(
    (approvalId: string, decision: ApprovalDecision) => {
      void respondApproval(approvalId, decision);
    },
    [respondApproval],
  );

  const {
    mode,
    setMode,
    toggleAlwaysOn,
    toggleAlwaysOnCall,
    isHoldingPtt,
    isVoiceActive,
    displayState,
    voiceError,
    pttButtonHandlers,
  } = usePushToTalk();

  const [draft, setDraft] = useState("");
  const [attachments, setAttachments] = useState<CommanderAttachment[]>([]);
  const [panelDragActive, setPanelDragActive] = useState(false);

  const dragDepthRef = useRef(0);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const dropzoneRef = useRef<AttachmentDropzoneHandle>(null);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 120)}px`;
  }, [draft]);

  const handleAddAttachments = useCallback((items: CommanderAttachment[]) => {
    setAttachments((prev) => [...prev, ...items]);
  }, []);

  const handleRemoveAttachment = useCallback((id: string) => {
    setAttachments((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const handleSend = useCallback(() => {
    if (sending) return;
    const trimmed = draft.trim();
    if (!trimmed && attachments.length === 0) return;

    const { prompt, image } = buildCommanderPayload(trimmed, attachments);
    if (!prompt && !image) return;

    setDraft("");
    setAttachments([]);
    void sendMessage(prompt, image, {
      preserveView: true,
      source: "harness_commander",
      activeWorkspacePath,
    });
  }, [sending, draft, attachments, activeWorkspacePath, sendMessage]);

  const handleSpawnWithAttachments = useCallback(() => {
    if (!onSpawnWithAttachments || attachments.length === 0) return;
    const goal = draft.trim() || "Inspect and work with the attached files";
    const harnessAttachments = attachments.map((item) => item.attachment);
    setDraft("");
    setAttachments([]);
    onSpawnWithAttachments(goal, harnessAttachments);
  }, [onSpawnWithAttachments, attachments, draft]);

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSend();
    }
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    const pastedFiles: File[] = [];
    if (items) {
      for (let i = 0; i < items.length; i += 1) {
        const item = items[i];
        if (item.kind === "file") {
          const file = item.getAsFile();
          if (file) pastedFiles.push(file);
        }
      }
    }
    if (pastedFiles.length > 0) {
      e.preventDefault();
      void dropzoneRef.current?.ingestFiles(pastedFiles);
    }
  };

  const handlePanelDragEnter = (e: DragEvent<HTMLElement>) => {
    if (e.dataTransfer?.types && !Array.from(e.dataTransfer.types).includes("Files")) {
      return;
    }
    e.preventDefault();
    dragDepthRef.current += 1;
    setPanelDragActive(true);
  };

  const handlePanelDragOver = (e: DragEvent<HTMLElement>) => {
    e.preventDefault();
  };

  const handlePanelDragLeave = (e: DragEvent<HTMLElement>) => {
    e.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setPanelDragActive(false);
    }
  };

  const handlePanelDrop = (e: DragEvent<HTMLElement>) => {
    e.preventDefault();
    dragDepthRef.current = 0;
    setPanelDragActive(false);
    const files = e.dataTransfer?.files;
    if (files && files.length > 0) {
      void dropzoneRef.current?.ingestFiles(files);
    }
  };

  const hasFeedItems = messages.length > 0 || voiceTranscripts.length > 0;
  const canSend = (draft.trim().length > 0 || attachments.length > 0) && !sending;
  const orbActive = isHoldingPtt || isVoiceActive;

  return (
    <aside
      aria-label="Clea Commander"
      data-testid="harness-commander-panel"
      style={{ width }}
      onDragEnter={handlePanelDragEnter}
      onDragOver={handlePanelDragOver}
      onDragLeave={handlePanelDragLeave}
      onDrop={handlePanelDrop}
      className="flex h-full shrink-0 flex-col border-l border-[var(--border)] bg-[var(--bg)] text-[var(--text)]"
    >
      {/* Calm Header matching Mockup */}
      <header className="flex h-14 shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] px-4">
        <div className="flex min-w-0 items-center gap-2">
          <h2 className="truncate text-[15px] font-semibold tracking-tight text-[var(--text)]">
            Clea
          </h2>
          <span
            data-testid="commander-voice-status"
            aria-live="polite"
            className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-muted)]"
          >
            <span
              className={cn("h-1.5 w-1.5 rounded-full", statusDotClass(displayState))}
              aria-hidden="true"
            />
            <span>{displayState}</span>
          </span>
          {pendingApprovalCount > 0 && (
            <span
              data-testid="commander-pending-approvals-badge"
              role="status"
              aria-live="polite"
              title={`${pendingApprovalCount} pending approval request${pendingApprovalCount === 1 ? "" : "s"}`}
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-amber-500/40 bg-[var(--warning-soft)] px-2 py-0.5 text-[10px] font-semibold text-[var(--warning)]"
            >
              <ShieldAlert className="h-3 w-3" aria-hidden="true" />
              <span>{pendingApprovalCount} pending</span>
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            disabled={sending || (!hasFeedItems && !sessionId)}
            onClick={() => {
              setDraft("");
              setAttachments([]);
              void newSession({ preserveView: true, clearVoice: true });
            }}
            aria-label="Clear commander chat"
            title="Start a fresh Clea thread"
            data-testid="commander-clear-chat"
            className="h-7 w-7 rounded-lg text-[var(--text-muted)] hover:text-[var(--danger)]"
          >
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>

          <div
            role="group"
            aria-label="Voice input mode"
            className="inline-flex shrink-0 items-center rounded-full border border-[var(--border)] bg-[var(--surface)] p-0.5"
          >
            <button
              type="button"
              aria-pressed={mode === "ptt"}
              onClick={() => setMode("ptt")}
              data-testid="commander-mode-ptt"
              className={cn(
                "rounded-full px-2 py-0.5 text-[10px] font-medium transition-colors cursor-pointer",
                mode === "ptt"
                  ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                  : "text-[var(--text-subtle)] hover:text-[var(--text)]",
              )}
            >
              PTT
            </button>
            <button
              type="button"
              aria-pressed={mode === "always_on"}
              onClick={() => setMode("always_on")}
              data-testid="commander-mode-always-on"
              className={cn(
                "rounded-full px-2 py-0.5 text-[10px] font-medium transition-colors cursor-pointer",
                mode === "always_on"
                  ? "bg-[var(--surface-elevated)] text-[var(--text)] shadow-2xs"
                  : "text-[var(--text-subtle)] hover:text-[var(--text)]",
              )}
            >
              Always-On
            </button>
          </div>
        </div>
      </header>

      {/* Unified Chronological Voice + Chat Feed */}
      <CommanderFeed
        messages={messages}
        voiceTranscripts={voiceTranscripts}
        onFocusAgent={onFocusAgent}
        onRespondApproval={handleRespondApproval}
      />

      {/* Compact Attachment Dropzone */}
      <AttachmentDropzone
        ref={dropzoneRef}
        attachments={attachments}
        onAddAttachments={handleAddAttachments}
        onRemoveAttachment={handleRemoveAttachment}
        compact={hasFeedItems}
        panelDragActive={panelDragActive}
        onSpawnWithAttachments={
          onSpawnWithAttachments && attachments.length > 0 ? handleSpawnWithAttachments : undefined
        }
      />

      {/* Bottom Dock: Signature Clea Avatar Hold-to-Talk Orb + Message Clea Input */}
      <div className="shrink-0 border-t border-[var(--border)] bg-[var(--bg-subtle)]/55 px-3.5 py-3 space-y-2">
        {voiceError && (
          <div
            role="alert"
            className="rounded-xl border border-red-500/35 bg-[var(--danger-soft)] px-3 py-1.5 text-[11px] text-[var(--danger)]"
          >
            {voiceError}
          </div>
        )}

        <div className="flex items-end gap-3">
          {/* Iconic Clea Avatar Voice Control */}
          {mode === "ptt" ? (
            <button
              type="button"
              data-testid="commander-ptt-button"
              aria-label="Hold to Talk"
              aria-pressed={isHoldingPtt}
              title="Hold to talk (Alt+Space)"
              {...pttButtonHandlers}
              className="group flex shrink-0 flex-col items-center gap-1 select-none cursor-pointer focus-visible:outline-none"
            >
              <span
                className={cn(
                  "flex h-11 w-11 items-center justify-center rounded-full p-[2px] transition-transform duration-150 group-active:scale-95",
                  orbActive ? "clea-sunset-ring-active" : "clea-sunset-ring",
                  orbAnimClass(displayState, orbActive),
                )}
              >
                <CleaAvatarImg className="h-full w-full rounded-full overflow-hidden bg-[var(--bg)]" />
              </span>
              <span
                className={cn(
                  "text-[10px] font-medium leading-none transition-colors",
                  orbActive ? "text-[var(--success)]" : "text-[var(--text-muted)]",
                )}
              >
                {orbActive ? "Listening…" : "Hold to talk"}
              </span>
            </button>
          ) : (
            <button
              type="button"
              data-testid="commander-always-on-toggle"
              aria-pressed={isVoiceActive}
              onClick={toggleAlwaysOnCall}
              title={isVoiceActive ? "Click to pause Always-On" : "Click to resume Always-On"}
              className="group flex shrink-0 flex-col items-center gap-1 select-none cursor-pointer focus-visible:outline-none"
            >
              <span
                className={cn(
                  "flex h-11 w-11 items-center justify-center rounded-full p-[2px] transition-transform duration-150 group-active:scale-95",
                  isVoiceActive
                    ? "clea-sunset-ring-active"
                    : "border border-[var(--border-strong)] bg-[var(--surface)] opacity-75 group-hover:opacity-100",
                  orbAnimClass(displayState, isVoiceActive),
                )}
              >
                <CleaAvatarImg className="h-full w-full rounded-full overflow-hidden bg-[var(--bg)]" />
              </span>
              <span
                className={cn(
                  "max-w-[78px] text-center text-[10px] font-medium leading-tight",
                  isVoiceActive ? "text-[var(--success)]" : "text-[var(--text-subtle)]",
                )}
              >
                {isVoiceActive ? "Always-On active" : "Always-On paused"}
              </span>
            </button>
          )}

          {/* Sleek Rounded Composer */}
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            {activeWorkspacePath && (
              <div
                title={activeWorkspacePath}
                className="flex items-center gap-1.5 px-1 text-[10px] text-[var(--text-subtle)]"
              >
                <Folder className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
                <span className="truncate">{workspaceBasename(activeWorkspacePath)}</span>
              </div>
            )}

            <form
              onSubmit={(e) => {
                e.preventDefault();
                handleSend();
              }}
              className="flex min-w-0 flex-1 flex-col gap-1 rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 transition-colors focus-within:border-[var(--accent-border)]"
            >
              <textarea
                ref={textareaRef}
                rows={1}
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={handleKeyDown}
                onPaste={handlePaste}
                placeholder="Message Clea…"
                aria-label="Ask Clea or command agents"
                className="max-h-28 min-h-[30px] w-full resize-none bg-transparent px-1 py-1 text-xs leading-relaxed text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
              />

              <div className="flex items-center justify-between gap-1">
                <div className="flex items-center gap-0.5">
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    onClick={() => dropzoneRef.current?.openFilePicker()}
                    aria-label="Attach files"
                    title="Attach files (PDF, code, TXT, images)"
                    className="h-6.5 w-6.5 rounded-lg"
                  >
                    <Paperclip className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    onClick={toggleAlwaysOn}
                    aria-label={
                      mode === "always_on" ? "Disable Always-On voice" : "Enable Always-On voice"
                    }
                    aria-pressed={mode === "always_on"}
                    title={
                      mode === "always_on" ? "Switch to Hold to talk" : "Switch to Always-On voice"
                    }
                    className={cn(
                      "h-6.5 w-6.5 rounded-lg",
                      mode === "always_on" && "bg-[var(--accent-soft)] text-[var(--accent)]",
                    )}
                  >
                    <Mic
                      className={cn(
                        "h-3.5 w-3.5",
                        mode === "always_on" && isVoiceActive && "text-[var(--success)]",
                      )}
                      aria-hidden="true"
                    />
                  </Button>
                </div>

                <Button
                  type="submit"
                  size="icon"
                  disabled={!canSend}
                  aria-label="Send command"
                  className="h-6.5 w-6.5 shrink-0 rounded-full"
                >
                  <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
              </div>
            </form>
          </div>
        </div>
      </div>
    </aside>
  );
});
