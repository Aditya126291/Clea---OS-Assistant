import {
  Activity,
  AudioLines,
  BookOpen,
  Download,
  Edit2,
  Monitor,
  Moon,
  MoreHorizontal,
  Pin,
  PinOff,
  Plus,
  Search,
  Settings,
  Sun,
  Trash2,
  X,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { ModeSidebarHeader } from "@/components/layout/ModeSidebarHeader";
import { Button } from "@/components/ui/button";
import { CleaAvatar } from "@/components/ui/clea-avatar";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Separator } from "@/components/ui/separator";
import { useTheme } from "@/lib/theme-context";
import { cn } from "@/lib/utils";
import { useHarnessStore } from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type { ConversationSummary } from "@/protocol/types";

function getLocalIsoDate(offsetDays = 0): string {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function formatConversationGroupLabel(dateStr: string, todayIso: string, yesterdayIso: string) {
  if (dateStr === todayIso) return "Today";
  if (dateStr === yesterdayIso) return "Yesterday";
  return dateStr;
}

export function Sidebar() {
  const connectionState = useCleaStore((s) => s.connectionState);
  const activeView = useCleaStore((s) => s.activeView);
  const setActiveView = useCleaStore((s) => s.setActiveView);
  const conversations = useCleaStore((s) => s.conversations);
  const sessionId = useCleaStore((s) => s.sessionId);
  const selectedConversation = useCleaStore((s) => s.selectedConversation);
  const openConversation = useCleaStore((s) => s.openConversation);
  const renameConversation = useCleaStore((s) => s.renameConversation);
  const pinConversation = useCleaStore((s) => s.pinConversation);
  const exportConversation = useCleaStore((s) => s.exportConversation);
  const deleteConversation = useCleaStore((s) => s.deleteConversation);
  const deleteAllConversations = useCleaStore((s) => s.deleteAllConversations);
  const newSession = useCleaStore((s) => s.newSession);
  const runningTaskCount = useCleaStore((s) =>
    s.tasks.reduce((count, t) => count + (t.status === "running" ? 1 : 0), 0),
  );
  const callOverlayOpen = useCleaStore((s) => s.callOverlayOpen);
  const callState = useCleaStore((s) => s.callState);
  const voiceState = useCleaStore((s) => s.voiceState);
  const startVoiceCall = useCleaStore((s) => s.startVoiceCall);
  const endVoiceCall = useCleaStore((s) => s.endVoiceCall);
  const setCommandPaletteOpen = useCleaStore((s) => s.setCommandPaletteOpen);

  // Surface pending Harness approvals gently on the Harness switch tab while in Chat mode.
  const harnessAttentionCount = useHarnessStore((s) => {
    let total = 0;
    for (const approvals of Object.values(s.pendingApprovalsByRun)) {
      for (const appr of approvals) {
        if (appr.status === "pending") total += 1;
      }
    }
    return total;
  });

  const isVoiceActive =
    callOverlayOpen ||
    callState === "active" ||
    callState === "connecting" ||
    (voiceState !== "idle" && voiceState !== "error");

  const [searchQuery, setSearchQuery] = useState("");
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState("");
  const [menuOpenSessionId, setMenuOpenSessionId] = useState<string | null>(null);
  const [historyMenuOpen, setHistoryMenuOpen] = useState(false);
  const [deleteDialogTarget, setDeleteDialogTarget] = useState<ConversationSummary | null>(null);
  const [deleteEpisodeChecked, setDeleteEpisodeChecked] = useState(false);
  const [deleteAllDialogOpen, setDeleteAllDialogOpen] = useState(false);
  const [deleteAllConfirmation, setDeleteAllConfirmation] = useState("");

  const { preference, cycleTheme } = useTheme();

  useEffect(() => {
    const handleDocumentClick = () => {
      setMenuOpenSessionId(null);
      setHistoryMenuOpen(false);
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setMenuOpenSessionId(null);
        setHistoryMenuOpen(false);
      }
    };
    document.addEventListener("click", handleDocumentClick);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("click", handleDocumentClick);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, []);

  const todayIso = getLocalIsoDate(0);
  const yesterdayIso = getLocalIsoDate(-1);

  const { pinnedItems, groupedUnpinned } = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const pinned: ConversationSummary[] = [];
    const unpinnedGroups = new Map<string, ConversationSummary[]>();

    for (const item of conversations) {
      if (query) {
        const hay = `${item.title} ${item.date}`.toLowerCase();
        if (!hay.includes(query)) continue;
      }
      if (item.pinned) {
        pinned.push(item);
      } else {
        const list = unpinnedGroups.get(item.date) ?? [];
        list.push(item);
        unpinnedGroups.set(item.date, list);
      }
    }
    return {
      pinnedItems: pinned,
      groupedUnpinned: Array.from(unpinnedGroups.entries()),
    };
  }, [conversations, searchQuery]);

  const handleSaveRename = async (sid: string) => {
    const trimmed = editingTitle.trim();
    setEditingSessionId(null);
    if (trimmed) {
      await renameConversation(sid, trimmed);
    }
  };

  const ThemeIcon = preference === "dark" ? Moon : preference === "light" ? Sun : Monitor;

  const renderItem = (conv: ConversationSummary) => {
    const isSelected =
      ((sessionId && sessionId === conv.session_id) ||
        selectedConversation?.sessionId === conv.session_id) &&
      activeView === "chat";

    const isEditing = editingSessionId === conv.session_id;
    const isMenuOpen = menuOpenSessionId === conv.session_id;
    const metaTooltip = `${conv.title} · ${conv.turns} ${conv.turns === 1 ? "turn" : "turns"} · ${conv.last_time}`;

    return (
      <div
        key={`${conv.date}-${conv.session_id}`}
        className={cn(
          "group relative flex w-full items-center justify-between rounded-xl px-3 py-1.5 text-left transition-colors",
          isSelected
            ? "bg-[var(--accent-soft)] text-[var(--text)]"
            : "text-[var(--text-muted)] hover:bg-[var(--surface)]/75 hover:text-[var(--text)]",
        )}
      >
        {isEditing ? (
          <form
            className="mr-1 flex-1"
            onSubmit={(e) => {
              e.preventDefault();
              void handleSaveRename(conv.session_id);
            }}
          >
            <input
              type="text"
              autoFocus
              value={editingTitle}
              onChange={(e) => setEditingTitle(e.target.value)}
              onBlur={() => void handleSaveRename(conv.session_id)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  e.stopPropagation();
                  setEditingSessionId(null);
                }
              }}
              className="w-full rounded-lg border border-[var(--accent-border)] bg-[var(--bg)] px-2 py-1 text-xs text-[var(--text)] focus:outline-none"
            />
          </form>
        ) : (
          <button
            type="button"
            title={metaTooltip}
            onClick={() => void openConversation(conv)}
            className="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
          >
            {conv.pinned && (
              <Pin className="h-3 w-3 shrink-0 rotate-45 text-[var(--accent)]" aria-hidden="true" />
            )}
            <span
              className={cn("truncate text-[13px]", isSelected ? "font-medium" : "font-normal")}
            >
              {conv.title}
            </span>
          </button>
        )}

        {!isEditing && (
          <div className="relative shrink-0">
            <button
              type="button"
              aria-label="Conversation options"
              aria-expanded={isMenuOpen}
              onClick={(e) => {
                e.stopPropagation();
                setMenuOpenSessionId(isMenuOpen ? null : conv.session_id);
              }}
              className={cn(
                "rounded-lg p-1 text-[var(--text-subtle)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer transition-opacity",
                isMenuOpen ? "opacity-100" : "opacity-0 group-hover:opacity-100 focus:opacity-100",
              )}
            >
              <MoreHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
            </button>

            {isMenuOpen && (
              <div
                role="menu"
                className="absolute right-0 top-7 z-50 min-w-[148px] rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-1 shadow-xl"
              >
                <button
                  type="button"
                  role="menuitem"
                  onClick={(e) => {
                    e.stopPropagation();
                    setMenuOpenSessionId(null);
                    setEditingSessionId(conv.session_id);
                    setEditingTitle(conv.title);
                  }}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs text-[var(--text)] hover:bg-[var(--surface-elevated)] cursor-pointer"
                >
                  <Edit2 className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                  Rename
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={(e) => {
                    e.stopPropagation();
                    setMenuOpenSessionId(null);
                    void pinConversation(conv.session_id, !conv.pinned);
                  }}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs text-[var(--text)] hover:bg-[var(--surface-elevated)] cursor-pointer"
                >
                  {conv.pinned ? (
                    <>
                      <PinOff className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                      Unpin
                    </>
                  ) : (
                    <>
                      <Pin className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                      Pin to top
                    </>
                  )}
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={(e) => {
                    e.stopPropagation();
                    setMenuOpenSessionId(null);
                    void exportConversation(conv.session_id);
                  }}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs text-[var(--text)] hover:bg-[var(--surface-elevated)] cursor-pointer"
                >
                  <Download className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                  Export
                </button>
                <Separator className="my-1" />
                <button
                  type="button"
                  role="menuitem"
                  onClick={(e) => {
                    e.stopPropagation();
                    setMenuOpenSessionId(null);
                    setDeleteDialogTarget(conv);
                    setDeleteEpisodeChecked(false);
                  }}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs text-[var(--danger)] hover:bg-red-500/10 cursor-pointer"
                >
                  <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  Delete
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    );
  };

  return (
    <aside
      aria-label="Sidebar"
      className="flex h-full w-64 shrink-0 flex-col border-r border-[var(--border)] bg-[var(--bg-subtle)]"
    >
      <ModeSidebarHeader
        mode="chat"
        connectionState={connectionState}
        onSelectMode={(next) => setActiveView(next)}
        onOpenCommandPalette={() => setCommandPaletteOpen(true)}
        harnessAttentionCount={harnessAttentionCount}
        avatarSlot={
          <CleaAvatar
            data-testid="sidebar-avatar"
            data-connection-state={connectionState}
            className={cn(
              "h-7 w-7 rounded-full overflow-hidden ring-[1.5px] transition-shadow",
              connectionState === "connected"
                ? "ring-[var(--accent)]/85 shadow-[0_0_12px_rgba(139,124,246,0.28)]"
                : "ring-zinc-500/60 dark:ring-zinc-600",
            )}
          />
        }
        navAriaLabel="Main sections"
      />

      {/* Search + New Chat */}
      <div className="shrink-0 space-y-2 px-3 pb-3">
        <div className="relative flex items-center">
          <Search
            className="pointer-events-none absolute left-3 h-3.5 w-3.5 text-[var(--text-subtle)]"
            aria-hidden="true"
          />
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search conversations"
            aria-label="Search conversations"
            className="h-9 w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] pl-8.5 pr-7 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] transition-colors focus:border-[var(--accent-border)] focus:outline-none"
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => setSearchQuery("")}
              aria-label="Clear search"
              className="absolute right-2 rounded p-0.5 text-[var(--text-subtle)] hover:text-[var(--text)] cursor-pointer"
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
        </div>

        <button
          type="button"
          onClick={() => void newSession()}
          className="flex h-9 w-full items-center justify-center gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface)]/75 text-xs font-medium text-[var(--text)] transition-all hover:border-[var(--border-strong)] hover:bg-[var(--surface-elevated)] active:scale-[0.99] cursor-pointer"
        >
          <Plus className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
          <span>New chat</span>
        </button>
      </div>

      {/* Conversation History */}
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-1">
        <div className="mb-1.5 flex items-center justify-between px-2">
          <span className="text-[11px] font-medium text-[var(--text-subtle)]">History</span>
          {conversations.length > 0 && (
            <div className="relative">
              <button
                type="button"
                aria-label="History options"
                aria-expanded={historyMenuOpen}
                onClick={(e) => {
                  e.stopPropagation();
                  setHistoryMenuOpen(!historyMenuOpen);
                }}
                className="rounded-lg p-1 text-[var(--text-subtle)] hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
              >
                <MoreHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
              {historyMenuOpen && (
                <div
                  role="menu"
                  className="absolute right-0 top-7 z-50 min-w-[176px] rounded-xl border border-[var(--border-strong)] bg-[var(--surface)] p-1 shadow-xl"
                >
                  <button
                    type="button"
                    role="menuitem"
                    onClick={(e) => {
                      e.stopPropagation();
                      setHistoryMenuOpen(false);
                      setDeleteAllConfirmation("");
                      setDeleteAllDialogOpen(true);
                    }}
                    className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs text-[var(--danger)] hover:bg-red-500/10 cursor-pointer"
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                    Delete all conversations
                  </button>
                </div>
              )}
            </div>
          )}
        </div>

        {pinnedItems.length === 0 && groupedUnpinned.length === 0 ? (
          <p className="px-2 py-3 text-xs text-[var(--text-subtle)]">
            {searchQuery.trim() ? "No matching conversations." : "No conversations yet."}
          </p>
        ) : (
          <div className="space-y-4 pb-3">
            {pinnedItems.length > 0 && (
              <div className="space-y-0.5">
                <div className="flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-medium text-[var(--text-subtle)]">
                  <Pin className="h-2.5 w-2.5 rotate-45" aria-hidden="true" />
                  <span>Pinned</span>
                </div>
                {pinnedItems.map(renderItem)}
              </div>
            )}

            {groupedUnpinned.map(([date, items]) => (
              <div key={date} className="space-y-0.5">
                <div className="px-2.5 py-1 text-[11px] font-medium text-[var(--text-subtle)]">
                  {formatConversationGroupLabel(date, todayIso, yesterdayIso)}
                </div>
                {items.map(renderItem)}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Quiet Footer Utilities */}
      <div
        data-testid="sidebar-footer"
        className="flex shrink-0 items-center justify-between gap-1 border-t border-[var(--border)] px-3 py-2.5"
      >
        <Button
          size="sm"
          variant={isVoiceActive ? "default" : "ghost"}
          onClick={() => {
            if (!callOverlayOpen) {
              void startVoiceCall();
            } else {
              void endVoiceCall();
            }
          }}
          aria-pressed={isVoiceActive}
          className={cn(
            "h-7 shrink-0 gap-1.5 rounded-xl px-2.5 text-xs",
            isVoiceActive && "shadow-xs",
          )}
        >
          <AudioLines className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>Voice</span>
        </Button>

        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={() => setActiveView("activity")}
            aria-label="Activity"
            aria-current={activeView === "activity" ? "page" : undefined}
            title={runningTaskCount > 0 ? `Activity (${runningTaskCount} running)` : "Activity"}
            className={cn(
              "relative flex h-7 w-7 items-center justify-center rounded-lg transition-colors cursor-pointer",
              activeView === "activity"
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "text-[var(--text-muted)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)]",
            )}
          >
            <Activity className="h-3.5 w-3.5" aria-hidden="true" />
            {runningTaskCount > 0 && (
              <span
                aria-hidden="true"
                className="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-[var(--warning)]"
              />
            )}
          </button>

          <button
            type="button"
            onClick={() => setActiveView("memory")}
            aria-label="Memory"
            aria-current={activeView === "memory" ? "page" : undefined}
            title="Memory"
            className={cn(
              "flex h-7 w-7 items-center justify-center rounded-lg transition-colors cursor-pointer",
              activeView === "memory"
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "text-[var(--text-muted)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)]",
            )}
          >
            <BookOpen className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={() => setActiveView("settings")}
            aria-label="Settings"
            aria-current={activeView === "settings" ? "page" : undefined}
            title="Settings"
            className={cn(
              "flex h-7 w-7 items-center justify-center rounded-lg transition-colors cursor-pointer",
              activeView === "settings"
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "text-[var(--text-muted)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)]",
            )}
          >
            <Settings className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={cycleTheme}
            aria-label={`Theme: ${preference}. Click to switch`}
            title={`Theme: ${preference}`}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-muted)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
          >
            <ThemeIcon className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>

      {/* Delete Single Conversation Dialog */}
      <Dialog
        open={deleteDialogTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteDialogTarget(null);
        }}
      >
        <DialogContent aria-label="Delete conversation confirmation" className="p-5">
          <DialogTitle className="text-sm font-semibold text-[var(--text)]">
            Delete conversation
          </DialogTitle>
          <DialogDescription className="mt-2 text-xs leading-relaxed text-[var(--text-muted)]">
            Deletes this conversation&apos;s transcript. Things Clea already remembered from it
            (facts, episode summaries) are kept and can be removed in Memory.
          </DialogDescription>
          <div className="mt-4">
            <label className="flex cursor-pointer select-none items-center gap-2 text-xs text-[var(--text)]">
              <input
                type="checkbox"
                checked={deleteEpisodeChecked}
                onChange={(e) => setDeleteEpisodeChecked(e.target.checked)}
                className="rounded border-[var(--border)] accent-[var(--accent)]"
              />
              Also delete its episode summary
            </label>
          </div>
          <div className="mt-5 flex justify-end gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => setDeleteDialogTarget(null)}
              className="text-xs"
            >
              Cancel
            </Button>
            <Button
              size="sm"
              variant="destructive"
              onClick={() => {
                if (deleteDialogTarget) {
                  void deleteConversation(deleteDialogTarget.session_id, deleteEpisodeChecked);
                  setDeleteDialogTarget(null);
                }
              }}
              className="text-xs"
            >
              Delete
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* Delete All Conversations Dialog */}
      <Dialog
        open={deleteAllDialogOpen}
        onOpenChange={(open) => {
          if (!open) {
            setDeleteAllDialogOpen(false);
            setDeleteAllConfirmation("");
          }
        }}
      >
        <DialogContent aria-label="Delete all conversations confirmation" className="p-5">
          <DialogTitle className="text-sm font-semibold text-[var(--text)]">
            Delete all conversations
          </DialogTitle>
          <DialogDescription className="mt-2 text-xs leading-relaxed text-[var(--text-muted)]">
            This will delete transcripts for all conversations. You can undo this action for 10
            seconds. To confirm, type{" "}
            <strong className="font-semibold text-[var(--danger)]">DELETE</strong> below:
          </DialogDescription>
          <div className="mt-4">
            <input
              type="text"
              autoFocus
              placeholder="Type DELETE to confirm"
              value={deleteAllConfirmation}
              onChange={(e) => setDeleteAllConfirmation(e.target.value)}
              className="w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--accent-border)] focus:outline-none"
            />
          </div>
          <div className="mt-5 flex justify-end gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                setDeleteAllDialogOpen(false);
                setDeleteAllConfirmation("");
              }}
              className="text-xs"
            >
              Cancel
            </Button>
            <Button
              size="sm"
              variant="destructive"
              disabled={deleteAllConfirmation !== "DELETE"}
              onClick={() => {
                if (deleteAllConfirmation === "DELETE") {
                  void deleteAllConversations();
                  setDeleteAllDialogOpen(false);
                  setDeleteAllConfirmation("");
                }
              }}
              className="text-xs"
            >
              Delete all
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </aside>
  );
}
