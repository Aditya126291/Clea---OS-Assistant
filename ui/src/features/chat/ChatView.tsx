import {
  ArrowLeft,
  ArrowUp,
  Check,
  Copy,
  FileText,
  ImageIcon,
  Layers,
  ListChecks,
  Mail,
  MessageSquarePlus,
  Mic,
  Paperclip,
  Phone,
  PhoneOff,
  RefreshCw,
  Sparkles,
  X,
} from "lucide-react";
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type KeyboardEvent,
} from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CleaAvatarImg } from "@/components/ui/clea-avatar-img";
import { ApprovalCard } from "@/features/approvals/ApprovalCard";
import { cn } from "@/lib/utils";
import { useHarnessStore } from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type { ApprovalDecision, ChatImageAttachment, ChatMessage } from "@/protocol/types";
import { MarkdownContent } from "./MarkdownContent";
import { ToolCallCard } from "./ToolCallCard";

interface PastedImageInfo {
  name: string;
  width: number;
  height: number;
  mimeType: string;
  dataBase64: string;
}

const MAX_PASTE_IMAGE_BYTES = 12 * 1024 * 1024;
const IMAGE_EXTENSION_RE = /\.(png|jpe?g|webp|gif|bmp)$/i;

const STARTER_PROMPTS = [
  { label: "Summarize my day", prompt: "Summarize what I worked on today", icon: FileText },
  {
    label: "Check open tasks",
    prompt: "What tasks or reminders do I have coming up?",
    icon: ListChecks,
  },
  { label: "Draft an email", prompt: "Help me draft a short, clear email about ", icon: Mail },
  { label: "Plan a task", prompt: "Help me break down a task into simple steps: ", icon: Sparkles },
] as const;

function getTimeGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 12) return "Good morning";
  if (hour < 18) return "Good afternoon";
  return "Good evening";
}

function isImageFileCandidate(file: File | null | undefined, itemType = ""): file is File {
  if (!file) return false;
  if (file.type.startsWith("image/") || itemType.startsWith("image/")) return true;
  return IMAGE_EXTENSION_RE.test(file.name);
}

function inferImageMimeType(file: File, fallbackMimeType: string): string {
  if (file.type.startsWith("image/")) return file.type;
  if (fallbackMimeType.startsWith("image/")) return fallbackMimeType;
  const lower = file.name.toLowerCase();
  if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
  if (lower.endsWith(".webp")) return "image/webp";
  if (lower.endsWith(".gif")) return "image/gif";
  if (lower.endsWith(".bmp")) return "image/bmp";
  return "image/png";
}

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
      className="inline-flex items-center gap-2 text-xs text-[var(--text-muted)]"
      aria-live="polite"
    >
      <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-[var(--accent)]" />
      {stillWorking ? "Still working…" : "Thinking…"}
    </span>
  );
}

const ChatMessageRow = memo(function ChatMessageRow({
  msg,
  isJoinPoint,
  onRespondApproval,
}: {
  msg: ChatMessage;
  isJoinPoint: boolean;
  onRespondApproval: (approvalId: string, decision: ApprovalDecision) => void;
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    if (!msg.content || typeof navigator === "undefined" || !navigator.clipboard) return;
    void navigator.clipboard.writeText(msg.content).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    });
  };

  return (
    <div className="space-y-4">
      {msg.role === "user" ? (
        <div className="flex justify-end">
          <div className="max-w-[78%] rounded-2xl border border-[var(--border)] bg-[var(--surface-elevated)] px-4 py-2.5 text-[14px] leading-relaxed text-[var(--text)]">
            <p className="whitespace-pre-wrap break-words">{msg.content}</p>
          </div>
        </div>
      ) : (
        <div className="group flex items-start gap-3.5">
          <CleaAvatarImg
            className={cn(
              "mt-0.5 h-8 w-8 shrink-0 rounded-full overflow-hidden ring-[1.5px] transition-shadow",
              msg.streaming
                ? "ring-[var(--accent)] shadow-[0_0_14px_rgba(139,124,246,0.38)]"
                : "ring-[var(--accent)]/60",
            )}
          />

          <div className="min-w-0 flex-1 space-y-3 pt-0.5">
            {msg.content ? (
              <MarkdownContent content={msg.content} />
            ) : msg.streaming ? (
              <StreamingIndicator />
            ) : null}

            {msg.toolCalls.length > 0 && (
              <div data-testid="message-tool-calls" className="space-y-2">
                {msg.toolCalls.map((call) => (
                  <ToolCallCard key={call.callId} call={call} />
                ))}
              </div>
            )}

            {msg.approvals.length > 0 && (
              <div className="space-y-2">
                {msg.approvals.map((approval) => (
                  <ApprovalCard
                    key={approval.approvalId}
                    approval={approval}
                    onRespond={onRespondApproval}
                  />
                ))}
              </div>
            )}

            {msg.error && (
              <div
                role="alert"
                className="rounded-xl border border-red-500/35 bg-[var(--danger-soft)] px-3.5 py-2.5 text-xs text-[var(--danger)]"
              >
                {msg.error}
              </div>
            )}

            {msg.content && !msg.streaming && (
              <div className="flex items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                <button
                  type="button"
                  onClick={handleCopy}
                  aria-label="Copy response"
                  className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] text-[var(--text-subtle)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
                >
                  {copied ? (
                    <>
                      <Check className="h-3 w-3 text-[var(--success)]" aria-hidden="true" />
                      <span className="text-[var(--success)]">Copied</span>
                    </>
                  ) : (
                    <>
                      <Copy className="h-3 w-3" aria-hidden="true" />
                      <span>Copy</span>
                    </>
                  )}
                </button>
              </div>
            )}
          </div>
        </div>
      )}

      {isJoinPoint && (
        <div className="my-6 flex items-center gap-3" aria-label="Continuing earlier conversation">
          <div className="flex-1 border-t border-[var(--border)]" />
          <span className="text-xs font-medium text-[var(--text-subtle)]">
            Continuing earlier conversation
          </span>
          <div className="flex-1 border-t border-[var(--border)]" />
        </div>
      )}
    </div>
  );
});

export function ChatView() {
  const messages = useCleaStore((s) => s.messages);
  const sending = useCleaStore((s) => s.sending);
  const sessionId = useCleaStore((s) => s.sessionId);
  const conversations = useCleaStore((s) => s.conversations);
  const selectedConversation = useCleaStore((s) => s.selectedConversation);
  const resumeLoading = useCleaStore((s) => s.resumeLoading);
  const resumeError = useCleaStore((s) => s.resumeError);
  const retryResume = useCleaStore((s) => s.retryResume);
  const sendMessage = useCleaStore((s) => s.sendMessage);
  const respondApproval = useCleaStore((s) => s.respondApproval);
  const handleRespondApproval = useCallback(
    (id: string, decision: ApprovalDecision) => {
      void respondApproval(id, decision);
    },
    [respondApproval],
  );
  const exitReadOnlyConversation = useCleaStore((s) => s.exitReadOnlyConversation);
  const newSession = useCleaStore((s) => s.newSession);
  const setActiveView = useCleaStore((s) => s.setActiveView);
  const callOverlayOpen = useCleaStore((s) => s.callOverlayOpen);
  const callState = useCleaStore((s) => s.callState);
  const voiceState = useCleaStore((s) => s.voiceState);
  const startVoiceCall = useCleaStore((s) => s.startVoiceCall);
  const endVoiceCall = useCleaStore((s) => s.endVoiceCall);

  const isVoiceActive =
    callOverlayOpen ||
    callState === "active" ||
    callState === "connecting" ||
    (voiceState !== "idle" && voiceState !== "error");

  const activeConversationTitle = useMemo(() => {
    if (!sessionId) return null;
    return conversations.find((c) => c.session_id === sessionId)?.title ?? null;
  }, [conversations, sessionId]);

  const [draft, setDraft] = useState("");
  const [pastedImage, setPastedImage] = useState<PastedImageInfo | null>(null);
  const [attachingImage, setAttachingImage] = useState(false);
  const [pasteError, setPasteError] = useState<string | null>(null);
  const pasteSeqRef = useRef(0);
  const pendingPasteRef = useRef<Promise<PastedImageInfo | null> | null>(null);
  const submittingRef = useRef(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const clearPastedImage = () => {
    pasteSeqRef.current += 1;
    pendingPasteRef.current = null;
    setAttachingImage(false);
    setPastedImage(null);
    setPasteError(null);
  };

  useEffect(() => {
    if (!selectedConversation) {
      inputRef.current?.focus();
    }
  }, [selectedConversation, sessionId]);

  const lastContent = messages[messages.length - 1]?.content;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "auto" });
  }, [messages.length, lastContent]);

  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [draft]);

  const attachImageFile = useCallback((file: File, fallbackMimeType = "") => {
    if (file.size > MAX_PASTE_IMAGE_BYTES) {
      pasteSeqRef.current += 1;
      pendingPasteRef.current = null;
      setAttachingImage(false);
      setPastedImage(null);
      setPasteError("Pasted image exceeds the 12 MiB limit.");
      return;
    }

    const seq = ++pasteSeqRef.current;
    const targetFile = file;
    const mimeType = inferImageMimeType(targetFile, fallbackMimeType);
    const imageName =
      targetFile.name && targetFile.name !== "image.png" ? targetFile.name : "clipboard_image.png";

    setPasteError(null);
    setPastedImage(null);
    setAttachingImage(true);

    const readPromise = new Promise<PastedImageInfo | null>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => {
        if (pasteSeqRef.current !== seq) {
          resolve(null);
          return;
        }
        const result = typeof reader.result === "string" ? reader.result : "";
        const commaIdx = result.indexOf(",");
        const dataBase64 = commaIdx !== -1 ? result.slice(commaIdx + 1) : result;
        if (!dataBase64) {
          setAttachingImage(false);
          setPasteError("Couldn't read pasted image.");
          resolve(null);
          return;
        }
        const hasObjUrl = typeof URL.createObjectURL === "function";
        const imgUrl = hasObjUrl ? URL.createObjectURL(targetFile) : result;
        const img = new window.Image();
        const finalize = (width: number, height: number) => {
          if (hasObjUrl) URL.revokeObjectURL?.(imgUrl);
          if (pasteSeqRef.current !== seq) {
            resolve(null);
            return;
          }
          const info: PastedImageInfo = {
            name: imageName,
            width,
            height,
            mimeType,
            dataBase64,
          };
          setPastedImage(info);
          setAttachingImage(false);
          resolve(info);
        };
        img.onload = () => finalize(img.naturalWidth || 800, img.naturalHeight || 600);
        img.onerror = () => finalize(800, 600);
        img.src = imgUrl;
      };
      reader.onerror = () => {
        if (pasteSeqRef.current === seq) {
          setAttachingImage(false);
          setPasteError("Couldn't read pasted image.");
        }
        resolve(null);
      };
      reader.readAsDataURL(targetFile);
    });

    pendingPasteRef.current = readPromise;
    void readPromise.finally(() => {
      if (pendingPasteRef.current === readPromise) {
        pendingPasteRef.current = null;
      }
    });
  }, []);

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    let file: File | null = null;
    let fallbackMimeType = "";
    if (items) {
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        if (item.type.startsWith("image/") || item.kind === "file") {
          const candidate = item.getAsFile();
          if (isImageFileCandidate(candidate, item.type)) {
            file = candidate;
            fallbackMimeType = item.type;
            break;
          }
        }
      }
    }
    if (!file && e.clipboardData?.files?.length) {
      for (let i = 0; i < e.clipboardData.files.length; i++) {
        const candidate = e.clipboardData.files[i];
        if (isImageFileCandidate(candidate)) {
          file = candidate;
          fallbackMimeType = candidate.type;
          break;
        }
      }
    }
    if (!file) return;

    e.preventDefault();
    attachImageFile(file, fallbackMimeType);
  };

  const handleFileInputChange = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file && isImageFileCandidate(file)) {
      attachImageFile(file, file.type);
    }
    e.target.value = "";
  };

  const handleSubmit = async () => {
    if (sending || submittingRef.current) return;
    const trimmed = draft.trim();
    const pendingPromise = pendingPasteRef.current;
    if (!trimmed && !pastedImage && !pendingPromise) return;

    let resolvedImage = pastedImage;
    if (!resolvedImage && pendingPromise) {
      submittingRef.current = true;
      try {
        resolvedImage = await pendingPromise;
      } finally {
        submittingRef.current = false;
      }
      if (!trimmed && !resolvedImage) return;
    }

    let textToSend = trimmed;
    let attachment: ChatImageAttachment | undefined;
    if (resolvedImage) {
      const imageTag = `[Attached image: ${resolvedImage.name} · ${resolvedImage.width}×${resolvedImage.height}]`;
      textToSend = trimmed ? `${trimmed}\n${imageTag}` : `Please inspect this image.\n${imageTag}`;
      attachment = {
        data_base64: resolvedImage.dataBase64,
        mime_type: resolvedImage.mimeType,
        name: resolvedImage.name,
        width: resolvedImage.width,
        height: resolvedImage.height,
      };
      clearPastedImage();
    }
    setDraft("");
    if (attachment) {
      void sendMessage(textToSend, attachment);
    } else {
      void sendMessage(textToSend);
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void handleSubmit();
    }
  };

  const handlePromoteToHarness = () => {
    const trimmedDraft = draft.trim();
    const lastUserMessage = [...messages]
      .reverse()
      .find((m) => m.role === "user")
      ?.content?.trim();
    const goal = trimmedDraft || lastUserMessage || "";
    if (goal) {
      useHarnessStore.getState().startNewRunDraft({
        goal,
        sourceChatSessionId: sessionId,
      });
    }
    setActiveView("harness");
  };

  const handleToggleTalk = () => {
    if (!callOverlayOpen && !isVoiceActive) {
      void startVoiceCall();
    } else {
      void endVoiceCall();
    }
  };

  if (selectedConversation) {
    return (
      <section aria-label="Saved conversation" className="flex h-full flex-col bg-[var(--bg)]">
        <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] px-6">
          <div className="flex min-w-0 items-center gap-2.5">
            <h1 className="truncate text-[15px] font-semibold tracking-tight text-[var(--text)]">
              {selectedConversation.title}
            </h1>
            <Badge variant="neutral">Saved · {selectedConversation.date}</Badge>
          </div>
          <div className="flex items-center gap-2">
            <Button size="sm" variant="outline" onClick={exitReadOnlyConversation}>
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              Live chat
            </Button>
            <Button size="sm" onClick={() => void newSession()}>
              <MessageSquarePlus className="h-3.5 w-3.5" aria-hidden="true" />
              New chat
            </Button>
          </div>
        </header>

        <div className="flex-1 overflow-y-auto px-6 py-7">
          <div className="mx-auto max-w-3xl space-y-6">
            {selectedConversation.turns.length === 0 ? (
              <p className="text-sm text-[var(--text-muted)]">No messages saved in this chat.</p>
            ) : (
              selectedConversation.turns.map((turn, idx) => (
                <div key={`${turn.time}-${idx}`} className="space-y-4">
                  <div className="flex justify-end">
                    <div className="max-w-[78%] rounded-2xl border border-[var(--border)] bg-[var(--surface-elevated)] px-4 py-2.5 text-[14px] leading-relaxed text-[var(--text)]">
                      <p className="whitespace-pre-wrap break-words">{turn.user}</p>
                    </div>
                  </div>
                  {turn.assistant && (
                    <div className="flex items-start gap-3.5">
                      <CleaAvatarImg className="mt-0.5 h-8 w-8 shrink-0 rounded-full overflow-hidden ring-[1.5px] ring-[var(--accent)]/60" />
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="text-[11px] font-medium text-[var(--text-subtle)]">
                          Clea · {turn.time}
                        </div>
                        <MarkdownContent content={turn.assistant} />
                      </div>
                    </div>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      </section>
    );
  }

  const hasContentForHarness = Boolean(draft.trim() || messages.length > 0);

  return (
    <section aria-label="Chat" className="flex h-full flex-col bg-[var(--bg)]">
      {/* Calm Single-Row Header */}
      <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] px-6">
        <div className="flex min-w-0 items-center gap-2.5">
          <h1
            title={sessionId ? `Session ${sessionId.slice(0, 8)}` : undefined}
            className="truncate text-[15px] font-semibold tracking-tight text-[var(--text)]"
          >
            {activeConversationTitle ?? "Chat"}
          </h1>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          {hasContentForHarness && (
            <Button
              size="sm"
              variant="ghost"
              onClick={handlePromoteToHarness}
              title="Hand off multi-step task to Harness"
              className="h-8 gap-1.5 rounded-xl px-2.5 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
            >
              <Layers className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Hand off</span>
            </Button>
          )}

          <button
            type="button"
            onClick={handleToggleTalk}
            aria-pressed={isVoiceActive}
            aria-label={isVoiceActive ? "End voice talk" : "Talk with Clea"}
            className={cn(
              "inline-flex h-8.5 items-center gap-2 rounded-xl border px-3.5 text-xs font-medium transition-all cursor-pointer active:scale-[0.98]",
              isVoiceActive
                ? "border-[var(--accent-border)] bg-[var(--accent-soft)] text-[var(--text)] shadow-xs"
                : "border-[var(--border)] bg-[var(--surface)] text-[var(--text)] hover:border-[var(--border-strong)] hover:bg-[var(--surface-elevated)]",
            )}
          >
            {isVoiceActive ? (
              <>
                <span className="h-2 w-2 animate-pulse rounded-full bg-[var(--success)]" />
                <PhoneOff className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
                <span>End talk</span>
              </>
            ) : (
              <>
                <Phone className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
                <span>Talk</span>
              </>
            )}
          </button>
        </div>
      </header>

      {/* Main Conversation Stream or Serene Empty State */}
      <div className="flex-1 overflow-y-auto px-6 py-7">
        <div className="mx-auto max-w-3xl space-y-6">
          {resumeLoading && messages.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-28 text-center">
              <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-full border border-[var(--border)] bg-[var(--surface)] animate-spin">
                <RefreshCw className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
              </div>
              <h2 className="text-sm font-medium text-[var(--text)]">Loading conversation…</h2>
            </div>
          ) : resumeError ? (
            <div className="flex flex-col items-center justify-center py-28 text-center">
              <div
                role="alert"
                className="mb-4 rounded-2xl border border-red-500/35 bg-[var(--danger-soft)] px-4 py-3 text-sm text-[var(--danger)]"
              >
                <p className="font-medium">Couldn&apos;t load this conversation</p>
                <p className="mt-1 text-xs opacity-85">{resumeError}</p>
              </div>
              <Button size="sm" variant="outline" onClick={() => void retryResume()}>
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Retry
              </Button>
            </div>
          ) : messages.length === 0 ? (
            <div className="flex min-h-[calc(100vh-22rem)] flex-col items-center justify-center py-10 text-center">
              <div className="clea-sunset-ring mb-5 rounded-full p-[2.5px]">
                <CleaAvatarImg className="h-16 w-16 rounded-full overflow-hidden bg-[var(--bg)]" />
              </div>
              <h2 className="text-2xl font-semibold tracking-tight text-[var(--text)]">
                {getTimeGreeting()}
              </h2>
              <p className="mt-1.5 text-sm text-[var(--text-muted)]">Ask Clea anything</p>

              <div className="mt-7 flex max-w-2xl flex-wrap items-center justify-center gap-2">
                {STARTER_PROMPTS.map((item) => {
                  const Icon = item.icon;
                  return (
                    <button
                      key={item.label}
                      type="button"
                      onClick={() => {
                        setDraft(item.prompt);
                        inputRef.current?.focus();
                      }}
                      className="inline-flex items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)]/80 px-3.5 py-2 text-xs font-medium text-[var(--text-muted)] transition-all hover:border-[var(--border-strong)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] active:scale-[0.98] cursor-pointer"
                    >
                      <Icon className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
                      <span>{item.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : (
            messages.map((msg, idx) => {
              const isJoinPoint = Boolean(
                msg.id.startsWith("resumed-") &&
                messages[idx + 1] &&
                !messages[idx + 1].id.startsWith("resumed-"),
              );

              return (
                <ChatMessageRow
                  key={msg.id}
                  msg={msg}
                  isJoinPoint={isJoinPoint}
                  onRespondApproval={handleRespondApproval}
                />
              );
            })
          )}
          <div ref={bottomRef} />
        </div>
      </div>

      {/* Floating Rounded Composer */}
      <div
        data-testid="chat-composer-container"
        className={cn(
          "bg-[var(--bg)] pt-2 pb-4 transition-[padding]",
          callOverlayOpen ? "pl-6 pr-68" : "px-6",
        )}
      >
        {pasteError && (
          <div
            role="alert"
            className="mx-auto mb-2.5 flex max-w-3xl items-center justify-between rounded-xl border border-red-500/35 bg-[var(--danger-soft)] px-3.5 py-2 text-xs text-[var(--danger)]"
          >
            <span className="truncate">{pasteError}</span>
            <button
              type="button"
              onClick={() => setPasteError(null)}
              aria-label="Dismiss image error"
              className="ml-2 rounded-lg p-0.5 hover:bg-red-500/15 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        {!pastedImage && attachingImage && (
          <div
            data-testid="pasted-image-loading"
            className="mx-auto mb-2.5 flex max-w-3xl items-center justify-between rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3.5 py-2 text-xs text-[var(--text-subtle)] shadow-xs"
          >
            <div className="flex items-center gap-2 truncate">
              <ImageIcon
                className="h-3.5 w-3.5 shrink-0 animate-pulse text-[var(--accent)]"
                aria-hidden="true"
              />
              <span className="truncate">Attaching image…</span>
            </div>
            <button
              type="button"
              onClick={clearPastedImage}
              aria-label="Cancel image attachment"
              className="ml-2 rounded-lg p-0.5 text-[var(--text-subtle)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text)] cursor-pointer"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        {pastedImage && (
          <div
            data-testid="pasted-image-badge"
            className="mx-auto mb-2.5 flex max-w-3xl items-center justify-between rounded-xl border border-[var(--accent-border)] bg-[var(--surface)] px-3.5 py-2 text-xs text-[var(--text)] shadow-xs"
          >
            <div className="flex items-center gap-2 truncate">
              <ImageIcon className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" aria-hidden="true" />
              <span className="truncate font-medium">
                {pastedImage.name} · {pastedImage.width}×{pastedImage.height}
              </span>
            </div>
            <button
              type="button"
              onClick={clearPastedImage}
              aria-label="Remove attached image"
              className="ml-2 rounded-lg p-0.5 text-[var(--text-subtle)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text)] cursor-pointer"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}

        <form
          className="mx-auto max-w-3xl rounded-2xl border border-[var(--border)] bg-[var(--surface)] px-3.5 pt-2.5 pb-2 shadow-sm transition-colors focus-within:border-[var(--accent-border)]"
          onSubmit={(e) => {
            e.preventDefault();
            void handleSubmit();
          }}
        >
          <input
            ref={fileInputRef}
            type="file"
            accept="image/*"
            onChange={handleFileInputChange}
            className="hidden"
            aria-hidden="true"
            tabIndex={-1}
          />

          <textarea
            ref={inputRef}
            rows={1}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            placeholder="Ask Clea anything…"
            aria-label="Message Clea"
            className="max-h-40 min-h-[40px] w-full resize-none bg-transparent px-1 py-1.5 text-[14px] leading-relaxed text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
          />

          <div className="mt-1 flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              aria-label="Attach image"
              title="Attach image"
              className="flex h-8 w-8 items-center justify-center rounded-full text-[var(--text-muted)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
            >
              <Paperclip className="h-4 w-4" aria-hidden="true" />
            </button>

            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={handleToggleTalk}
                aria-label={isVoiceActive ? "Stop voice" : "Start voice"}
                title={isVoiceActive ? "Stop voice call" : "Start voice call"}
                className={cn(
                  "flex h-8 w-8 items-center justify-center rounded-full transition-colors cursor-pointer",
                  isVoiceActive
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "text-[var(--text-muted)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)]",
                )}
              >
                <Mic className="h-4 w-4" aria-hidden="true" />
              </button>

              <Button
                type="submit"
                size="icon"
                disabled={(!draft.trim() && !pastedImage && !attachingImage) || sending}
                aria-label="Send message"
                className="h-8 w-8 shrink-0 rounded-full"
              >
                <ArrowUp className="h-4 w-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </form>

        <p className="mx-auto mt-2.5 max-w-3xl text-center text-[11px] text-[var(--text-subtle)]">
          Clea asks before doing anything important on your PC.
        </p>
      </div>
    </section>
  );
}
