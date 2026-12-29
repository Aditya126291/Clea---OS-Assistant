import { create } from "zustand";
import { CleaClient, type CleaClientOptions } from "./client";
import { setHarnessClient, useHarnessStore } from "./harnessStore";
import type {
  AppView,
  ApprovalDecision,
  CallState,
  ChatImageAttachment,
  ChatMessage,
  ChatSource,
  CleaEvent,
  ConnectionState,
  ConversationSummary,
  ConversationTurn,
  ConversationSearchHit,
  VoiceHistoryMessageItem,
  EpisodeItem,
  MemoryArchiveItem,
  MemorySectionItem,
  MemoryStatusResult,
  RiskTier,
  ScreenCaptureTarget,
  SettingsGetResult,
  TaskState,
  TaskStatusData,
  TranscriptData,
  TranscriptSummaryItem,
  TranscriptsGetResult,
  UsageData,
  VoiceState,
} from "./types";

export interface SelectedConversation {
  date: string;
  sessionId: string;
  title: string;
  turns: ConversationTurn[];
}

export interface UndoToastState {
  message: string;
  sessionId: string | null;
  expiresAt: number;
}

export interface CleaStoreState {
  connectionState: ConnectionState;
  reconnectAttempt: number;
  lastError: string | null;
  activeView: AppView;
  previousView: AppView;
  commandPaletteOpen: boolean;

  sessionId: string | null;
  messages: ChatMessage[];
  sending: boolean;

  conversations: ConversationSummary[];
  conversationsLoading: boolean;
  selectedConversation: SelectedConversation | null;
  resumedSessionId: string | null;
  resumeLoading: boolean;
  resumeError: string | null;
  undoToast: UndoToastState | null;

  tasks: TaskStatusData[];

  memoryLongTerm: string;
  memoryDays: string[];
  selectedMemoryDay: string | null;
  memoryDailyContent: string;
  memoryLoading: boolean;
  lastConsolidated: string | null;
  failedConsolidation: string | null;
  episodes: EpisodeItem[];
  memoryFacts: MemorySectionItem[];
  memoryArchive: MemoryArchiveItem[];
  memoryArchiveRaw: string;
  memoryStatus: MemoryStatusResult | null;
  reconsolidating: Record<string, boolean>;
  transcripts: TranscriptSummaryItem[];
  selectedTranscript: TranscriptsGetResult | null;
  memorySubView: "overview" | "transcripts";

  settings: SettingsGetResult | null;
  settingsLoading: boolean;

  voiceState: VoiceState;
  voiceError: string | null;
  callState: CallState;
  activeCallId: string | null;
  callOverlayOpen: boolean;
  screenCaptureActive: boolean;
  screenCaptureTarget: ScreenCaptureTarget | null;
  voiceTranscripts: TranscriptData[];
  voiceHistoryMessages: VoiceHistoryMessageItem[];
  voiceHistoryLoading: boolean;
  lastCallUsage: UsageData | null;

  connect: (clientOptions?: CleaClientOptions) => void;
  disconnect: () => void;
  retryNow: () => void;
  setActiveView: (view: AppView) => void;
  toggleCompanionLog: () => void;
  setMemorySubView: (view: "overview" | "transcripts") => void;
  setCommandPaletteOpen: (open: boolean) => void;
  setCallOverlayOpen: (open: boolean) => void;
  syncVoiceStatus: () => Promise<boolean>;
  startVoiceCall: () => Promise<void>;
  endVoiceCall: () => Promise<void>;
  loadVoiceHistory: () => Promise<void>;
  searchConversations: (query: string, limit?: number) => Promise<ConversationSearchHit[]>;
  postToActiveChat: (content: string, label?: string) => Promise<boolean>;
  clearError: () => void;

  newSession: (options?: { preserveView?: boolean; clearVoice?: boolean }) => Promise<void>;
  sendMessage: (
    text: string,
    image?: ChatImageAttachment,
    options?: {
      preserveView?: boolean;
      source?: ChatSource;
      activeWorkspacePath?: string | null;
    },
  ) => Promise<void>;
  respondApproval: (approvalId: string, decision: ApprovalDecision) => Promise<void>;

  loadConversations: (options?: { trailing?: boolean }) => Promise<void>;
  openConversation: (summary: ConversationSummary) => Promise<void>;
  exitReadOnlyConversation: () => void;
  renameConversation: (sessionId: string, newTitle: string) => Promise<void>;
  pinConversation: (sessionId: string, pinned: boolean) => Promise<void>;
  exportConversation: (sessionId: string) => Promise<void>;
  deleteConversation: (sessionId: string, deleteEpisodes?: boolean) => Promise<void>;
  deleteAllConversations: () => Promise<void>;
  undoDelete: () => Promise<void>;
  dismissUndoToast: () => void;
  retryResume: () => Promise<void>;

  loadMemory: (options?: { trailing?: boolean }) => Promise<void>;
  loadDailyMemory: (day: string) => Promise<void>;
  loadEpisodes: (options?: { trailing?: boolean }) => Promise<void>;
  loadMemoryFacts: (options?: { trailing?: boolean }) => Promise<void>;
  loadMemoryArchive: (options?: { trailing?: boolean }) => Promise<void>;
  loadMemoryStatus: (options?: { trailing?: boolean }) => Promise<void>;
  reconsolidate: (sessionId: string) => Promise<boolean>;
  forgetFact: (id: string, query?: string) => Promise<boolean>;
  loadTranscripts: (options?: { trailing?: boolean }) => Promise<void>;
  openTranscript: (sessionId: string) => Promise<void>;
  emitDevSampleTask: () => Promise<void>;
  loadSettings: () => Promise<void>;

  applyEvent: (event: CleaEvent) => void;
}

let activeClient: CleaClient | null = null;
let localMsgSeq = 0;
let sessionEpoch = 0;
let voiceSyncEpoch = 0;
let voiceOverlayAutoOpened = false;

function isActiveVoiceState(state: VoiceState | null | undefined): boolean {
  return (
    state === "listening" ||
    state === "thinking" ||
    state === "speaking" ||
    state === "reconnecting"
  );
}

function nextRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID().replace(/-/g, "");
  }
  localMsgSeq += 1;
  return `req-${Date.now().toString(16)}-${localMsgSeq}`;
}

function updateAssistantByRequest(
  messages: ChatMessage[],
  requestId: string | null | undefined,
  updater: (msg: ChatMessage) => ChatMessage,
): ChatMessage[] {
  if (requestId) {
    const idx = messages.findIndex((m) => m.id === requestId && m.role === "assistant");
    if (idx !== -1) {
      const next = [...messages];
      next[idx] = updater(next[idx]);
      return next;
    }
  }
  // Fallback to the latest streaming assistant message if request_id wasn't matched
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i].role === "assistant" && messages[i].streaming) {
      const next = [...messages];
      next[i] = updater(next[i]);
      return next;
    }
  }
  return messages;
}

function isRiskTier(value: unknown): value is RiskTier {
  return value === "read_only" || value === "reversible" || value === "destructive";
}

const ACTIVE_SESSION_STORAGE_KEY = "clea:active_session_id";

function isQuickAskWindow(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return new URLSearchParams(window.location.search).get("window") === "quick-ask";
  } catch {
    return false;
  }
}

function readStoredSessionId(): string | null {
  if (typeof window === "undefined" || isQuickAskWindow()) return null;
  try {
    const raw = window.sessionStorage.getItem(ACTIVE_SESSION_STORAGE_KEY);
    return raw && raw.trim() ? raw.trim() : null;
  } catch {
    return null;
  }
}

function writeStoredSessionId(sessionId: string | null): void {
  if (typeof window === "undefined" || isQuickAskWindow()) return;
  try {
    if (sessionId && sessionId.trim()) {
      window.sessionStorage.setItem(ACTIVE_SESSION_STORAGE_KEY, sessionId.trim());
    } else {
      window.sessionStorage.removeItem(ACTIVE_SESSION_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors in restricted contexts
  }
}

const FALLBACK_REVERSIBLE_OS_TOOLS = new Set([
  "gui_action",
  "open_url",
  "ui_act",
  "ui_batch",
  "open_or_focus_app",
  "click_ui_element",
  "locate_visual_target",
  "control_system",
  "control_media_volume",
  "write_clipboard",
  "transform_clipboard",
  "save_clipboard_to_file",
  "open_path_or_url",
  "manage_window",
  "manage_file",
  "run_desktop_task",
  "steer_desktop_task",
  "cancel_desktop_task",
  "task.run",
  "task.steer",
  "task.cancel",
]);

const toolRiskMapCache = new WeakMap<
  NonNullable<SettingsGetResult["tools"]>,
  Map<string, RiskTier>
>();

function getToolRiskLookup(tools: NonNullable<SettingsGetResult["tools"]>): Map<string, RiskTier> {
  let cached = toolRiskMapCache.get(tools);
  if (!cached) {
    cached = new Map<string, RiskTier>();
    for (const t of tools) {
      if (isRiskTier(t.risk_level)) {
        cached.set(t.name.trim().toLowerCase(), t.risk_level);
      }
    }
    toolRiskMapCache.set(tools, cached);
  }
  return cached;
}

export function resolveToolRiskLevel(
  tc: Record<string, unknown>,
  tools?: SettingsGetResult["tools"],
): RiskTier {
  if (isRiskTier(tc.risk_level)) {
    return tc.risk_level;
  }
  if (tc.risk_level === "mutating") {
    return "reversible";
  }
  const toolName = typeof tc.name === "string" ? tc.name.trim() : "";
  const normalizedName = toolName.toLowerCase().replace(/^os\./, "");
  if (normalizedName === "locate_visual_target") {
    const args = tc.arguments as Record<string, unknown> | undefined;
    const rawAction =
      typeof args?.action === "string" ? args.action.trim().toLowerCase() : "locate";
    if (!rawAction || rawAction === "locate") {
      return "read_only";
    }
  }
  if (toolName && tools && tools.length > 0) {
    const lookup = getToolRiskLookup(tools);
    const hit = lookup.get(toolName.toLowerCase()) ?? lookup.get(normalizedName);
    if (hit) {
      return hit;
    }
  }
  if (FALLBACK_REVERSIBLE_OS_TOOLS.has(normalizedName)) {
    return "reversible";
  }
  return "read_only";
}

const inFlightLoads = new Map<string, Promise<void>>();
const pendingTrailingLoads = new Map<string, () => Promise<void>>();
let loadEpoch = 0;

function resetInFlightLoads(): void {
  loadEpoch += 1;
  inFlightLoads.clear();
  pendingTrailingLoads.clear();
}

function coalesceLoad(
  key: string,
  fn: () => Promise<void>,
  options?: { trailing?: boolean },
): Promise<void> {
  const existing = inFlightLoads.get(key);
  if (existing) {
    if (options?.trailing) {
      pendingTrailingLoads.set(key, fn);
    }
    return existing;
  }
  const runEpoch = loadEpoch;
  const promise = (async () => {
    let nextFn: (() => Promise<void>) | undefined = fn;
    while (nextFn && loadEpoch === runEpoch) {
      const current = nextFn;
      nextFn = undefined;
      await current();
      if (loadEpoch !== runEpoch) break;
      const queued = pendingTrailingLoads.get(key);
      if (queued) {
        pendingTrailingLoads.delete(key);
        nextFn = queued;
      }
    }
  })().finally(() => {
    if (inFlightLoads.get(key) === promise) {
      inFlightLoads.delete(key);
    }
  });
  inFlightLoads.set(key, promise);
  return promise;
}

function mapToolCallRecord(
  tc: Record<string, unknown>,
  callId: string,
  tools?: SettingsGetResult["tools"],
) {
  return {
    callId,
    name: (tc.name as string) || "tool",
    arguments: (tc.arguments as Record<string, unknown>) || {},
    riskLevel: resolveToolRiskLevel(tc, tools),
    status: (tc.is_error === true ? "error" : "done") as "error" | "done",
    output: typeof tc.output === "string" ? tc.output : undefined,
    durationMs: typeof tc.duration_ms === "number" ? tc.duration_ms : undefined,
  };
}

export function mapTranscriptMessages(
  sessionId: string,
  rawMessages: ReadonlyArray<{
    role: string;
    text: string;
    tool_calls?: Array<Record<string, unknown>>;
  }>,
  tools?: SettingsGetResult["tools"],
): ChatMessage[] {
  return rawMessages.map((m, idx) => ({
    id: `resumed-${sessionId}-${idx}`,
    role: (m.role === "user" ? "user" : "assistant") as "user" | "assistant",
    content: m.text,
    streaming: false,
    toolCalls: (m.tool_calls || []).map((tc, tcIdx) =>
      mapToolCallRecord(tc, `tc-${idx}-${tcIdx}`, tools),
    ),
    approvals: [],
  }));
}

let undoToastTimer: ReturnType<typeof setTimeout> | null = null;

function notifyChatFocus(sessionId: string | null): void {
  if (activeClient?.isConnected) {
    void activeClient
      .request("chat.focus", sessionId ? { session_id: sessionId, clear: false } : { clear: true })
      .catch(() => {});
  }
}

export const useCleaStore = create<CleaStoreState>((set, get) => ({
  connectionState: "idle",
  reconnectAttempt: 0,
  lastError: null,
  activeView: "chat",
  previousView: "chat",
  commandPaletteOpen: false,

  sessionId: null,
  messages: [],
  sending: false,

  conversations: [],
  conversationsLoading: false,
  selectedConversation: null,
  resumedSessionId: null,
  resumeLoading: false,
  resumeError: null,
  undoToast: null,

  tasks: [],

  memoryLongTerm: "",
  memoryDays: [],
  selectedMemoryDay: null,
  memoryDailyContent: "",
  memoryLoading: false,
  lastConsolidated: null,
  failedConsolidation: null,
  episodes: [],
  memoryFacts: [],
  memoryArchive: [],
  memoryArchiveRaw: "",
  memoryStatus: null,
  reconsolidating: {},
  transcripts: [],
  selectedTranscript: null,
  memorySubView: "overview",

  settings: null,
  settingsLoading: false,

  voiceState: "idle",
  voiceError: null,
  callState: "idle",
  activeCallId: null,
  callOverlayOpen: false,
  screenCaptureActive: false,
  screenCaptureTarget: null,
  voiceTranscripts: [],
  voiceHistoryMessages: [],
  voiceHistoryLoading: false,
  lastCallUsage: null,

  connect: (clientOptions = {}) => {
    resetInFlightLoads();
    if (activeClient) {
      activeClient.dispose();
    }
    set({ connectionState: "connecting", lastError: null });

    const client = new CleaClient({
      ...clientOptions,
      onConnected: () => {
        const disconnectedAt = new Date().toISOString();
        set((state) => ({
          connectionState: "connected",
          reconnectAttempt: 0,
          lastError: null,
          sending: false,
          messages: state.messages.map((m) => (m.streaming ? { ...m, streaming: false } : m)),
          tasks: state.tasks.map((t) =>
            t.status === "running" || t.status === "queued"
              ? {
                  ...t,
                  status: "failed",
                  detail: t.detail ?? "Interrupted by daemon restart",
                  finished_at: t.finished_at ?? disconnectedAt,
                }
              : t,
          ),
        }));
        const currentSid = get().sessionId || readStoredSessionId();
        if (currentSid) {
          if (get().sessionId !== currentSid) {
            set({ sessionId: currentSid, resumedSessionId: currentSid });
          }
          if (get().activeView === "chat") {
            notifyChatFocus(currentSid);
          } else {
            notifyChatFocus(null);
          }
          void activeClient
            ?.request("conversation.resume", { session_id: currentSid })
            .then((res) => {
              if (get().messages.length === 0 && res.messages) {
                set({
                  sessionId: res.session_id,
                  resumedSessionId: res.session_id,
                  messages: mapTranscriptMessages(
                    res.session_id,
                    res.messages,
                    get().settings?.tools,
                  ),
                });
              }
            })
            .catch(() => {
              writeStoredSessionId(null);
              void get().newSession();
            });
        } else {
          void get().newSession();
        }
        void get().loadConversations();
        void get().loadSettings();
        void get().syncVoiceStatus();
        void useHarnessStore.getState().handleReconnect();
        clientOptions.onConnected?.();
      },
      onDisconnected: (reason, attempt) => {
        set({
          connectionState: reason,
          reconnectAttempt: attempt,
        });
        clientOptions.onDisconnected?.(reason, attempt);
      },
      onEvent: (event) => {
        if (event.event?.startsWith("harness.")) {
          useHarnessStore.getState().applyHarnessEvent(event);
        } else {
          get().applyEvent(event);
        }
        clientOptions.onEvent?.(event);
      },
    });
    activeClient = client;
    setHarnessClient(client);
    void client.connect();
  },

  disconnect: () => {
    resetInFlightLoads();
    if (activeClient) {
      activeClient.dispose();
      activeClient = null;
    }
    setHarnessClient(null);
    voiceOverlayAutoOpened = false;
    set({ connectionState: "idle", reconnectAttempt: 0 });
  },

  retryNow: () => {
    if (!activeClient) {
      get().connect();
      return;
    }
    set({ connectionState: "connecting", lastError: null });
    activeClient.retryNow();
  },

  setActiveView: (view) => {
    const current = get().activeView;
    if (current !== "voice") {
      set({ previousView: current });
    }
    set({ activeView: view });
    if (view !== "chat") {
      notifyChatFocus(null);
    } else {
      const sid = get().resumedSessionId || get().sessionId || null;
      notifyChatFocus(sid);
    }
  },
  toggleCompanionLog: () => {
    const current = get().activeView;
    if (current === "voice") {
      const prev = get().previousView;
      const target = prev && prev !== "voice" ? prev : "activity";
      get().setActiveView(target);
    } else {
      set({ previousView: current });
      get().setActiveView("voice");
    }
  },
  setMemorySubView: (view) => set({ memorySubView: view }),
  setCommandPaletteOpen: (open) => set({ commandPaletteOpen: open }),
  setCallOverlayOpen: (open) => {
    if (!open) {
      voiceOverlayAutoOpened = false;
    }
    set({ callOverlayOpen: open });
  },

  syncVoiceStatus: async () => {
    if (!activeClient?.isConnected) return false;
    const epoch = voiceSyncEpoch;
    try {
      const status = await activeClient.request("voice.status", {});
      const daemonCallState = status.call_state ?? "idle";
      const daemonVoiceState = status.voice_state ?? "idle";
      const isActive =
        daemonCallState === "active" ||
        daemonCallState === "connecting" ||
        isActiveVoiceState(daemonVoiceState);

      if (epoch !== voiceSyncEpoch) {
        if (isActive && status.call_id) {
          set((state) =>
            state.callState !== "idle" && !state.activeCallId
              ? { activeCallId: status.call_id ?? null }
              : {},
          );
        }
        return isActive;
      }

      if (isActive) {
        voiceOverlayAutoOpened = true;
        set((state) => ({
          activeCallId: status.call_id ?? state.activeCallId,
          callState: daemonCallState === "idle" ? "active" : daemonCallState,
          voiceState: isActiveVoiceState(daemonVoiceState) ? daemonVoiceState : "listening",
          voiceError: null,
          callOverlayOpen: true,
          screenCaptureActive: Boolean(status.screen_capture_active),
          screenCaptureTarget: status.screen_capture_target ?? null,
        }));
        return true;
      }

      voiceOverlayAutoOpened = false;
      set((state) => {
        const preserveError = state.voiceState === "error" && Boolean(state.voiceError);
        return {
          activeCallId: null,
          callState: "idle",
          voiceState: preserveError ? "error" : "idle",
          voiceError: preserveError ? state.voiceError : null,
          callOverlayOpen: preserveError ? state.callOverlayOpen : false,
          screenCaptureActive: false,
          screenCaptureTarget: null,
        };
      });
      return false;
    } catch {
      return false;
    }
  },

  loadVoiceHistory: async () => {
    if (!activeClient?.isConnected) return;
    set({ voiceHistoryLoading: true });
    try {
      const res = await activeClient.request("voice.history", { limit: 200 });
      set({ voiceHistoryMessages: res.messages ?? [], voiceHistoryLoading: false });
    } catch {
      set({ voiceHistoryLoading: false });
    }
  },

  searchConversations: async (query: string, limit: number = 5) => {
    if (!activeClient?.isConnected) return [];
    try {
      const res = await activeClient.request("voice.search_conversations", { query, limit });
      return res.results ?? [];
    } catch {
      return [];
    }
  },

  postToActiveChat: async (content: string, label?: string) => {
    if (!activeClient?.isConnected) return false;
    try {
      const res = await activeClient.request("voice.post_to_active_chat", { content, label });
      return res.ok;
    } catch {
      return false;
    }
  },

  startVoiceCall: async () => {
    if (!activeClient?.isConnected) {
      set({
        callOverlayOpen: true,
        voiceState: "error",
        voiceError: "Daemon not connected.",
      });
      return;
    }

    const { callState, activeCallId, voiceState } = get();
    if (callState === "active" || callState === "connecting" || activeCallId) {
      set({
        callOverlayOpen: true,
        voiceError: null,
        voiceState: isActiveVoiceState(voiceState) ? voiceState : "listening",
      });
      void get().syncVoiceStatus();
      return;
    }

    voiceSyncEpoch += 1;
    set({ callOverlayOpen: true, voiceError: null });
    try {
      const res = await activeClient.request("voice.start_call", { trigger: "ui" });
      voiceSyncEpoch += 1;
      set((state) => ({
        activeCallId: res.call_id ?? state.activeCallId,
        callState: res.call_state ?? "active",
        voiceState: isActiveVoiceState(res.voice_state)
          ? (res.voice_state as VoiceState)
          : isActiveVoiceState(state.voiceState)
            ? state.voiceState
            : "thinking",
        voiceError: null,
        callOverlayOpen: true,
      }));
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/already active/i.test(msg)) {
        const attached = await get().syncVoiceStatus();
        if (attached) {
          return;
        }
      }
      voiceOverlayAutoOpened = false;
      set({
        voiceState: "error",
        voiceError: msg || "Voice process not running.",
      });
    }
  },

  endVoiceCall: async () => {
    const { activeCallId, callState, voiceState } = get();
    voiceSyncEpoch += 1;
    voiceOverlayAutoOpened = false;
    const hasLiveCall =
      Boolean(activeCallId) ||
      callState === "active" ||
      callState === "connecting" ||
      isActiveVoiceState(voiceState);
    if (activeClient?.isConnected && hasLiveCall) {
      try {
        await activeClient.request(
          "voice.end_call",
          activeCallId
            ? {
                call_id: activeCallId,
                reason: "ui_button",
              }
            : {
                reason: "ui_button",
              },
        );
      } catch (err) {
        console.error("Failed ending voice call:", err);
      }
    }
    set({
      callOverlayOpen: false,
      voiceState: "idle",
      voiceError: null,
      callState: "idle",
      activeCallId: null,
      screenCaptureActive: false,
      screenCaptureTarget: null,
    });
  },
  clearError: () => set({ lastError: null }),

  newSession: async (options) => {
    notifyChatFocus(null);
    writeStoredSessionId(null);
    const epoch = ++sessionEpoch;
    set((state) => ({
      sessionId: null,
      messages: [],
      selectedConversation: null,
      resumedSessionId: null,
      resumeLoading: false,
      resumeError: null,
      activeView: options?.preserveView ? state.activeView : "chat",
      ...(options?.clearVoice ? { voiceTranscripts: [] } : {}),
      sending: false,
      lastError: null,
    }));
    if (!activeClient?.isConnected) return;
    try {
      const res = await activeClient.request("session.new", {});
      if (epoch !== sessionEpoch || get().sessionId !== null) return;
      writeStoredSessionId(res.session_id);
      set({ sessionId: res.session_id });
    } catch (err) {
      if (epoch === sessionEpoch) {
        set({ lastError: err instanceof Error ? err.message : String(err) });
      }
    }
  },

  sendMessage: async (
    rawText: string,
    image?: ChatImageAttachment,
    options?: {
      preserveView?: boolean;
      source?: ChatSource;
      activeWorkspacePath?: string | null;
    },
  ) => {
    const text = rawText.trim();
    if ((!text && !image) || get().sending || !activeClient?.isConnected) return;

    const epoch = ++sessionEpoch;
    let sessionId = get().sessionId;
    if (!sessionId) {
      try {
        const res = await activeClient.request("session.new", {});
        sessionId = res.session_id;
        writeStoredSessionId(sessionId);
        set({ sessionId });
        notifyChatFocus(sessionId);
      } catch (err) {
        set({ lastError: err instanceof Error ? err.message : String(err) });
        return;
      }
    } else {
      writeStoredSessionId(sessionId);
      notifyChatFocus(sessionId);
    }

    const requestId = nextRequestId();
    const displayText =
      text ||
      (image
        ? `Please inspect this image.\n[Attached image: ${image.name ?? "clipboard_image.png"}]`
        : "");
    const userMsg: ChatMessage = {
      id: `user-${requestId}`,
      role: "user",
      content: displayText,
      streaming: false,
      toolCalls: [],
      approvals: [],
    };

    const assistantMsg: ChatMessage = {
      id: requestId,
      role: "assistant",
      content: "",
      streaming: true,
      toolCalls: [],
      approvals: [],
    };

    set((state) => ({
      selectedConversation: null,
      activeView: options?.preserveView ? state.activeView : "chat",
      sending: true,
      lastError: null,
      messages: [...state.messages, userMsg, assistantMsg],
    }));

    try {
      // chat.send may wait for tool calls and user approvals; give it a generous timeout (10m)
      const trimmedWorkspace = options?.activeWorkspacePath?.trim();
      const params = {
        text,
        ...(image ? { image } : {}),
        ...(options?.source ? { source: options.source } : {}),
        ...(trimmedWorkspace ? { active_workspace_path: trimmedWorkspace } : {}),
      };
      const res = await activeClient.request("chat.send", params, {
        id: requestId,
        sessionId,
        timeoutMs: 600_000,
      });
      if (epoch !== sessionEpoch) return;
      set((state) => ({
        sending: false,
        messages: state.messages.map((m) =>
          m.id === requestId
            ? {
                ...m,
                streaming: false,
                content: res.text || m.content || "",
                toolCalls:
                  m.toolCalls.length > 0
                    ? m.toolCalls.map((tc) =>
                        tc.status === "running" ? { ...tc, status: "done" as const } : tc,
                      )
                    : Array.isArray(res.tool_calls) && res.tool_calls.length > 0
                      ? res.tool_calls.map((tc, tcIdx) =>
                          mapToolCallRecord(tc, `tc-${requestId}-${tcIdx}`, state.settings?.tools),
                        )
                      : m.toolCalls,
              }
            : m,
        ),
      }));
      void get().loadConversations({ trailing: true });
    } catch (err) {
      if (epoch !== sessionEpoch) return;
      const message = err instanceof Error ? err.message : String(err);
      set((state) => ({
        sending: false,
        lastError: message,
        messages: state.messages.map((m) =>
          m.id === requestId ? { ...m, streaming: false, error: message } : m,
        ),
      }));
    }
  },

  respondApproval: async (approvalId, decision) => {
    if (!activeClient?.isConnected) return;
    set((state) => ({
      messages: state.messages.map((m) => ({
        ...m,
        approvals: m.approvals.map((a) =>
          a.approvalId === approvalId && a.status === "pending"
            ? { ...a, status: "submitting", decision }
            : a,
        ),
      })),
    }));

    try {
      await activeClient.request(
        "approval.respond",
        { approval_id: approvalId, decision },
        { sessionId: get().sessionId },
      );
    } catch (err) {
      set((state) => ({
        lastError: err instanceof Error ? err.message : String(err),
        messages: state.messages.map((m) => ({
          ...m,
          approvals: m.approvals.map((a) =>
            a.approvalId === approvalId && a.status === "submitting"
              ? { ...a, status: "pending", decision: undefined }
              : a,
          ),
        })),
      }));
    }
  },

  loadConversations: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "conversations.list",
      async () => {
        if (!activeClient?.isConnected) return;
        set({ conversationsLoading: true });
        try {
          const res = await activeClient.request("conversations.list", {});
          set({ conversations: res.conversations, conversationsLoading: false });
        } catch {
          set({ conversationsLoading: false });
        }
      },
      options,
    );
  },

  openConversation: async (summary) => {
    if (!activeClient?.isConnected) return;
    const epoch = ++sessionEpoch;
    notifyChatFocus(summary.session_id);
    set({
      activeView: "chat",
      sessionId: summary.session_id,
      resumedSessionId: summary.session_id,
      resumeLoading: true,
      resumeError: null,
      selectedConversation: null,
    });
    try {
      const res = await activeClient.request("conversation.resume", {
        session_id: summary.session_id,
      });
      if (epoch !== sessionEpoch) return;
      const msgs: ChatMessage[] = mapTranscriptMessages(
        res.session_id,
        res.messages,
        get().settings?.tools,
      );
      writeStoredSessionId(res.session_id);
      set({
        sessionId: res.session_id,
        resumedSessionId: res.session_id,
        messages: msgs,
        resumeLoading: false,
        resumeError: null,
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(message)) {
        set((state) => ({
          conversations: state.conversations.filter((c) => c.session_id !== summary.session_id),
          transcripts: state.transcripts.filter((t) => t.session_id !== summary.session_id),
          selectedTranscript:
            state.selectedTranscript?.session_id === summary.session_id
              ? null
              : state.selectedTranscript,
          selectedConversation:
            state.selectedConversation?.sessionId === summary.session_id
              ? null
              : state.selectedConversation,
          resumeLoading: epoch === sessionEpoch ? false : state.resumeLoading,
        }));
        if (
          epoch === sessionEpoch &&
          (get().sessionId === summary.session_id || get().resumedSessionId === summary.session_id)
        ) {
          void get().newSession();
        }
        void get().loadConversations({ trailing: true });
        void get().loadTranscripts({ trailing: true });
        void get().loadMemory({ trailing: true });
        return;
      }
      if (epoch !== sessionEpoch) return;
      set({
        resumeLoading: false,
        resumeError: message,
      });
    }
  },

  exitReadOnlyConversation: () => {
    notifyChatFocus(null);
    set({ selectedConversation: null, activeView: "chat" });
  },

  retryResume: async () => {
    const sid = get().resumedSessionId || get().sessionId;
    if (!sid || !activeClient?.isConnected) return;
    const epoch = ++sessionEpoch;
    set({ resumeLoading: true, resumeError: null });
    try {
      const res = await activeClient.request("conversation.resume", {
        session_id: sid,
      });
      if (epoch !== sessionEpoch) return;
      const msgs: ChatMessage[] = mapTranscriptMessages(
        res.session_id,
        res.messages,
        get().settings?.tools,
      );
      writeStoredSessionId(res.session_id);
      set({
        sessionId: res.session_id,
        resumedSessionId: res.session_id,
        messages: msgs,
        resumeLoading: false,
        resumeError: null,
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(message)) {
        set((state) => ({
          conversations: state.conversations.filter((c) => c.session_id !== sid),
          transcripts: state.transcripts.filter((t) => t.session_id !== sid),
          selectedTranscript:
            state.selectedTranscript?.session_id === sid ? null : state.selectedTranscript,
          selectedConversation:
            state.selectedConversation?.sessionId === sid ? null : state.selectedConversation,
          resumeLoading: epoch === sessionEpoch ? false : state.resumeLoading,
        }));
        if (epoch === sessionEpoch && (get().sessionId === sid || get().resumedSessionId === sid)) {
          void get().newSession();
        }
        void get().loadConversations({ trailing: true });
        void get().loadTranscripts({ trailing: true });
        void get().loadMemory({ trailing: true });
        return;
      }
      if (epoch !== sessionEpoch) return;
      set({
        resumeLoading: false,
        resumeError: message,
      });
    }
  },

  renameConversation: async (sessionId: string, newTitle: string) => {
    if (!activeClient?.isConnected) return;
    const trimmed = newTitle.trim();
    if (!trimmed) return;
    try {
      const res = await activeClient.request("conversation.rename", {
        session_id: sessionId,
        title: trimmed,
      });
      const finalTitle = res.title || trimmed;
      set((state) => ({
        conversations: state.conversations.map((c) =>
          c.session_id === sessionId ? { ...c, title: finalTitle } : c,
        ),
      }));
    } catch (err) {
      set({ lastError: err instanceof Error ? err.message : String(err) });
    }
  },

  pinConversation: async (sessionId: string, pinned: boolean) => {
    if (!activeClient?.isConnected) return;
    try {
      await activeClient.request("conversation.pin", {
        session_id: sessionId,
        pinned,
      });
      set((state) => ({
        conversations: state.conversations.map((c) =>
          c.session_id === sessionId ? { ...c, pinned } : c,
        ),
      }));
      void get().loadConversations({ trailing: true });
    } catch (err) {
      set({ lastError: err instanceof Error ? err.message : String(err) });
    }
  },

  exportConversation: async (sessionId: string) => {
    if (!activeClient?.isConnected) return;
    try {
      const res = await activeClient.request("conversation.export", {
        session_id: sessionId,
      });
      if (window.cleaDesktop?.saveFile) {
        await window.cleaDesktop.saveFile(res.filename, res.content);
      } else {
        const blob = new Blob([res.content], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = res.filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
      }
    } catch (err) {
      set({ lastError: err instanceof Error ? err.message : String(err) });
    }
  },

  deleteConversation: async (sessionId: string, deleteEpisodes?: boolean) => {
    if (!activeClient?.isConnected) return;
    try {
      await activeClient.request("conversation.delete", {
        session_id: sessionId,
        delete_episodes: !!deleteEpisodes,
      });

      set((state) => ({
        conversations: state.conversations.filter((c) => c.session_id !== sessionId),
        transcripts: state.transcripts.filter((t) => t.session_id !== sessionId),
        selectedTranscript:
          state.selectedTranscript?.session_id === sessionId ? null : state.selectedTranscript,
        selectedConversation:
          state.selectedConversation?.sessionId === sessionId ? null : state.selectedConversation,
      }));

      const resumeErr = get().resumeError;
      if (
        get().sessionId === sessionId ||
        get().resumedSessionId === sessionId ||
        Boolean(resumeErr && resumeErr.includes(sessionId))
      ) {
        void get().newSession({ preserveView: true });
      }

      if (undoToastTimer) {
        clearTimeout(undoToastTimer);
        undoToastTimer = null;
      }
      set({
        undoToast: {
          sessionId,
          expiresAt: Date.now() + 10_000,
          message: "Conversation deleted",
        },
      });
      undoToastTimer = setTimeout(() => {
        set((state) => (state.undoToast?.sessionId === sessionId ? { undoToast: null } : {}));
        undoToastTimer = null;
      }, 10_000);

      void get().loadConversations({ trailing: true });
      void get().loadTranscripts({ trailing: true });
      void get().loadMemory({ trailing: true });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(message)) {
        set((state) => ({
          conversations: state.conversations.filter((c) => c.session_id !== sessionId),
          transcripts: state.transcripts.filter((t) => t.session_id !== sessionId),
          selectedTranscript:
            state.selectedTranscript?.session_id === sessionId ? null : state.selectedTranscript,
          selectedConversation:
            state.selectedConversation?.sessionId === sessionId ? null : state.selectedConversation,
          lastError: null,
        }));
        const resumeErr = get().resumeError;
        if (
          get().sessionId === sessionId ||
          get().resumedSessionId === sessionId ||
          Boolean(resumeErr && resumeErr.includes(sessionId))
        ) {
          void get().newSession({ preserveView: true });
        }
        void get().loadConversations({ trailing: true });
        void get().loadTranscripts({ trailing: true });
        void get().loadMemory({ trailing: true });
      } else {
        set({ lastError: message });
      }
    }
  },

  deleteAllConversations: async () => {
    if (!activeClient?.isConnected) return;
    try {
      await activeClient.request("conversation.delete_all", {
        confirmation: "DELETE",
      });
      set({
        conversations: [],
        transcripts: [],
        selectedTranscript: null,
        selectedConversation: null,
      });
      if (
        get().sessionId ||
        get().resumedSessionId ||
        get().resumeError ||
        get().messages.length > 0
      ) {
        void get().newSession({ preserveView: true });
      }

      if (undoToastTimer) {
        clearTimeout(undoToastTimer);
        undoToastTimer = null;
      }
      set({
        undoToast: {
          sessionId: "*",
          expiresAt: Date.now() + 10_000,
          message: "All conversations deleted",
        },
      });
      undoToastTimer = setTimeout(() => {
        set((state) => (state.undoToast?.sessionId === "*" ? { undoToast: null } : {}));
        undoToastTimer = null;
      }, 10_000);

      void get().loadConversations({ trailing: true });
      void get().loadTranscripts({ trailing: true });
      void get().loadMemory({ trailing: true });
    } catch (err) {
      set({ lastError: err instanceof Error ? err.message : String(err) });
    }
  },

  undoDelete: async () => {
    const toast = get().undoToast;
    if (!toast || !activeClient?.isConnected) return;
    const target = toast.sessionId;
    if (undoToastTimer) {
      clearTimeout(undoToastTimer);
      undoToastTimer = null;
    }
    set({ undoToast: null });
    try {
      const paramSid = target === "*" ? undefined : target || undefined;
      await activeClient.request(
        "conversation.undo_delete",
        paramSid ? { session_id: paramSid } : {},
      );
      void get().loadTranscripts({ trailing: true });
      void get().loadMemory({ trailing: true });
      await get().loadConversations({ trailing: true });
    } catch (err) {
      set({ lastError: err instanceof Error ? err.message : String(err) });
    }
  },

  dismissUndoToast: () => {
    if (undoToastTimer) {
      clearTimeout(undoToastTimer);
      undoToastTimer = null;
    }
    set({ undoToast: null });
  },

  loadMemory: async (options) => {
    if (!activeClient?.isConnected) return;
    // Fire companion memory RPCs in parallel immediately (with matching trailing semantics)
    // so post-mutation refreshes never get dropped while an earlier load is in flight.
    void get().loadEpisodes(options);
    void get().loadMemoryFacts(options);
    void get().loadMemoryArchive(options);
    void get().loadMemoryStatus(options);
    return coalesceLoad(
      "memory.get",
      async () => {
        if (!activeClient?.isConnected) return;
        set({ memoryLoading: true });
        try {
          const res = await activeClient.request("memory.get", {});
          const days = res.days ?? [];
          const prevDay = get().selectedMemoryDay;
          const activeDay = prevDay && days.includes(prevDay) ? prevDay : (days[0] ?? null);
          let dailyContent = "";
          if (activeDay) {
            const daily = await activeClient.request("memory.get_daily", { date: activeDay });
            dailyContent = daily.content;
          }
          set({
            memoryLongTerm: res.long_term,
            memoryDays: days,
            selectedMemoryDay: activeDay,
            memoryDailyContent: dailyContent,
            lastConsolidated: res.last_consolidated ?? null,
            failedConsolidation: res.failed_consolidation ?? null,
            memoryLoading: false,
          });
        } catch {
          set({ memoryLoading: false });
        }
      },
      options,
    );
  },

  loadDailyMemory: async (day: string) => {
    if (!activeClient?.isConnected) return;
    set({ selectedMemoryDay: day, memoryLoading: true });
    try {
      const daily = await activeClient.request("memory.get_daily", { date: day });
      set({ memoryDailyContent: daily.content, memoryLoading: false });
    } catch {
      set({ memoryLoading: false });
    }
  },

  loadEpisodes: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "memory.episodes",
      async () => {
        if (!activeClient?.isConnected) return;
        try {
          const res = await activeClient.request("memory.episodes", { limit: 50 });
          set({ episodes: res.episodes });
        } catch {
          // keep existing episodes
        }
      },
      options,
    );
  },

  loadMemoryFacts: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "memory.facts",
      async () => {
        if (!activeClient?.isConnected) return;
        try {
          const res = await activeClient.request("memory.facts", {});
          set({
            memoryFacts: res.sections ?? [],
            lastConsolidated: res.last_consolidated ?? null,
            failedConsolidation: res.failed_consolidation ?? null,
          });
        } catch {
          // keep existing
        }
      },
      options,
    );
  },

  loadMemoryArchive: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "memory.archive",
      async () => {
        if (!activeClient?.isConnected) return;
        try {
          const res = await activeClient.request("memory.archive", {});
          set({
            memoryArchive: res.entries ?? [],
            memoryArchiveRaw: res.raw ?? "",
          });
        } catch {
          // keep existing
        }
      },
      options,
    );
  },

  loadMemoryStatus: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "memory.status",
      async () => {
        if (!activeClient?.isConnected) return;
        try {
          const res = await activeClient.request("memory.status", {});
          set({
            memoryStatus: res,
          });
        } catch {
          // keep existing
        }
      },
      options,
    );
  },

  reconsolidate: async (sessionId: string) => {
    if (!activeClient?.isConnected) return false;
    set((s) => ({ reconsolidating: { ...s.reconsolidating, [sessionId]: true } }));
    try {
      const res = await activeClient.request("memory.reconsolidate", { session_id: sessionId });
      void get().loadMemory({ trailing: true });
      return res.ok;
    } catch {
      return false;
    } finally {
      set((s) => {
        const next = { ...s.reconsolidating };
        delete next[sessionId];
        return { reconsolidating: next };
      });
    }
  },

  forgetFact: async (id: string, query?: string) => {
    if (!activeClient?.isConnected) return false;
    try {
      const res = await activeClient.request("memory.forget", { id, query: query ?? id });
      void get().loadMemory({ trailing: true });
      return res.ok ?? true;
    } catch {
      return false;
    }
  },

  loadTranscripts: async (options) => {
    if (!activeClient?.isConnected) return;
    return coalesceLoad(
      "transcripts.list",
      async () => {
        if (!activeClient?.isConnected) return;
        try {
          const res = await activeClient.request("transcripts.list", { limit: 50 });
          set({ transcripts: res.transcripts });
        } catch {
          // keep existing transcripts
        }
      },
      options,
    );
  },

  openTranscript: async (sessionId: string) => {
    if (!activeClient?.isConnected) return;
    try {
      const res = await activeClient.request("transcripts.get", { session_id: sessionId });
      set({ selectedTranscript: res });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(message)) {
        set((state) => ({
          selectedTranscript: null,
          transcripts: state.transcripts.filter((t) => t.session_id !== sessionId),
          conversations: state.conversations.filter((c) => c.session_id !== sessionId),
        }));
        void get().loadTranscripts({ trailing: true });
        void get().loadConversations({ trailing: true });
      } else {
        set({ selectedTranscript: null });
      }
    }
  },

  emitDevSampleTask: async () => {
    if (!activeClient?.isConnected) return;
    try {
      await activeClient.request("dev.emit_sample_task", {});
    } catch {
      // ignore
    }
  },

  loadSettings: async () => {
    if (!activeClient?.isConnected) return;
    set({ settingsLoading: true });
    try {
      const settings = await activeClient.request("settings.get", {});
      set({ settings, settingsLoading: false });
    } catch {
      set({ settingsLoading: false });
    }
  },

  applyEvent: (event: CleaEvent) => {
    if (event.event?.startsWith("harness.")) {
      useHarnessStore.getState().applyHarnessEvent(event);
      return;
    }
    switch (event.event) {
      case "assistant_token": {
        const delta = event.data.text;
        set((state) => ({
          messages: updateAssistantByRequest(state.messages, event.request_id, (m) => ({
            ...m,
            content: m.content + delta,
          })),
        }));
        break;
      }
      case "tool_call_started": {
        const d = event.data;
        set((state) => {
          if (event.session_id && state.sessionId && event.session_id !== state.sessionId) {
            return state;
          }
          return {
            messages: updateAssistantByRequest(state.messages, event.request_id, (m) => {
              const resolvedRisk = resolveToolRiskLevel(
                { name: d.name, arguments: d.arguments, risk_level: d.risk_level },
                state.settings?.tools,
              );
              const exists = m.toolCalls.some((tc) => tc.callId === d.call_id);
              if (exists) {
                return {
                  ...m,
                  toolCalls: m.toolCalls.map((tc) =>
                    tc.callId === d.call_id
                      ? { ...tc, riskLevel: resolvedRisk, arguments: d.arguments ?? tc.arguments }
                      : tc,
                  ),
                };
              }
              return {
                ...m,
                toolCalls: [
                  ...m.toolCalls,
                  {
                    callId: d.call_id,
                    name: d.name,
                    arguments: d.arguments ?? {},
                    riskLevel: resolvedRisk,
                    status: "running",
                  },
                ],
              };
            }),
          };
        });
        break;
      }
      case "tool_call_finished": {
        const d = event.data;
        set((state) => {
          if (event.session_id && state.sessionId && event.session_id !== state.sessionId) {
            return state;
          }
          return {
            messages: updateAssistantByRequest(state.messages, event.request_id, (m) => {
              const exists = m.toolCalls.some((tc) => tc.callId === d.call_id);
              if (!exists) {
                return {
                  ...m,
                  toolCalls: [
                    ...m.toolCalls,
                    {
                      callId: d.call_id,
                      name: d.name,
                      arguments: {},
                      riskLevel: resolveToolRiskLevel({ name: d.name }, state.settings?.tools),
                      status: d.is_error ? "error" : "done",
                      output: d.output,
                      durationMs: d.duration_ms,
                    },
                  ],
                };
              }
              return {
                ...m,
                toolCalls: m.toolCalls.map((tc) =>
                  tc.callId === d.call_id
                    ? {
                        ...tc,
                        status: d.is_error ? "error" : "done",
                        output: d.output,
                        durationMs: d.duration_ms,
                      }
                    : tc,
                ),
              };
            }),
          };
        });
        break;
      }
      case "approval_requested": {
        const d = event.data;
        set((state) => ({
          messages: updateAssistantByRequest(state.messages, event.request_id, (m) => ({
            ...m,
            approvals: [
              ...m.approvals,
              {
                approvalId: d.approval_id,
                callId: d.call_id ?? null,
                tool: d.tool,
                arguments: d.arguments ?? {},
                riskLevel: d.risk_level,
                timeoutSeconds: d.timeout_seconds,
                status: "pending",
              },
            ],
          })),
        }));
        break;
      }
      case "approval_resolved": {
        const d = event.data;
        set((state) => ({
          messages: state.messages.map((m) => ({
            ...m,
            approvals: m.approvals.map((a) =>
              a.approvalId === d.approval_id
                ? { ...a, status: "resolved", decision: d.decision, reason: d.reason }
                : a,
            ),
          })),
        }));
        break;
      }
      case "task_status": {
        const task = event.data;
        if (task.kind === "chat_turn") {
          break;
        }
        set((state) => {
          const existingIdx = state.tasks.findIndex((t) => t.task_id === task.task_id);
          if (existingIdx === -1) {
            return { tasks: [task, ...state.tasks].slice(0, 50) };
          }
          const next = [...state.tasks];
          next[existingIdx] = task;
          return { tasks: next.slice(0, 50) };
        });
        break;
      }
      case "task.progress": {
        const p = event.data;
        const progressStatus: TaskState = p.status ?? "running";
        const detail =
          p.summary || (p.tool ? `Step ${p.step}/${p.max_steps}: ${p.tool}` : undefined);
        const nowIso = new Date().toISOString();
        set((state) => {
          const existingIdx = state.tasks.findIndex((t) => t.task_id === p.task_id);
          if (existingIdx === -1) {
            const synthetic: TaskStatusData = {
              task_id: p.task_id,
              title: p.summary || `Desktop task (${p.task_id.slice(0, 8)})`,
              status: progressStatus,
              started_at: nowIso,
              kind: "agent_run",
              detail,
            };
            return { tasks: [synthetic, ...state.tasks].slice(0, 50) };
          }
          const next = [...state.tasks];
          const prev = next[existingIdx];
          next[existingIdx] = {
            ...prev,
            status: progressStatus,
            detail: detail ?? prev.detail,
            finished_at:
              progressStatus === "succeeded" ||
              progressStatus === "failed" ||
              progressStatus === "cancelled"
                ? nowIso
                : prev.finished_at,
          };
          return { tasks: next.slice(0, 50) };
        });
        break;
      }
      case "voice_state": {
        voiceSyncEpoch += 1;
        const nextState = event.data.state;
        const errorMsg =
          ("error" in event.data && typeof event.data.error === "string"
            ? event.data.error
            : null) ?? (nextState === "error" ? "Voice error" : null);
        const activeVoice = isActiveVoiceState(nextState);
        let shouldHydrateCallId = false;

        set((state) => {
          if (nextState === "error") {
            voiceOverlayAutoOpened = false;
            return {
              voiceState: "error",
              voiceError: errorMsg,
              callOverlayOpen: true,
            };
          }
          if (activeVoice) {
            if (!state.callOverlayOpen) {
              voiceOverlayAutoOpened = true;
            }
            if (!state.activeCallId && activeClient?.isConnected) {
              shouldHydrateCallId = true;
            }
            return {
              voiceState: nextState,
              voiceError: null,
              callState: state.callState === "idle" ? "active" : state.callState,
              callOverlayOpen: true,
            };
          }
          // Transition back to idle: auto-close when opened by a daemon/wake-word call
          const shouldAutoClose = voiceOverlayAutoOpened || Boolean(state.activeCallId);
          voiceOverlayAutoOpened = false;
          return {
            voiceState: "idle",
            voiceError: null,
            callState: shouldAutoClose ? "idle" : state.callState,
            activeCallId: shouldAutoClose ? null : state.activeCallId,
            screenCaptureActive: shouldAutoClose ? false : state.screenCaptureActive,
            screenCaptureTarget: shouldAutoClose ? null : state.screenCaptureTarget,
            callOverlayOpen: shouldAutoClose ? false : state.callOverlayOpen,
          };
        });
        if (shouldHydrateCallId) {
          void get().syncVoiceStatus();
        }
        break;
      }
      case "call_started": {
        voiceSyncEpoch += 1;
        voiceOverlayAutoOpened = true;
        set((state) => ({
          activeCallId: event.data.call_id,
          callState: event.data.call_state ?? "active",
          voiceState: isActiveVoiceState(state.voiceState) ? state.voiceState : "thinking",
          voiceError: null,
          callOverlayOpen: true,
          voiceTranscripts: [],
        }));
        break;
      }
      case "call_ended": {
        voiceSyncEpoch += 1;
        voiceOverlayAutoOpened = false;
        set((state) => ({
          activeCallId: null,
          callState: event.data.call_state ?? "idle",
          voiceState: state.voiceState === "error" ? "error" : "idle",
          screenCaptureActive: false,
          screenCaptureTarget: null,
          callOverlayOpen: state.voiceState === "error" ? true : false,
        }));
        void get().loadVoiceHistory();
        break;
      }
      case "transcript": {
        const entry = event.data;
        set((state) => {
          const trimmedText = entry.text.trim();
          const lastTranscript = state.voiceTranscripts[state.voiceTranscripts.length - 1];
          const isDuplicateTranscript =
            Boolean(lastTranscript) &&
            lastTranscript.role === entry.role &&
            lastTranscript.text.trim() === trimmedText &&
            Boolean(lastTranscript.final) === Boolean(entry.final);
          const nextVoiceTranscripts = isDuplicateTranscript
            ? state.voiceTranscripts
            : [...state.voiceTranscripts, entry].slice(-200);
          let nextHistory = state.voiceHistoryMessages;
          if (entry.final && trimmedText) {
            const currentCallId = state.activeCallId || undefined;
            const lastHistory = state.voiceHistoryMessages[state.voiceHistoryMessages.length - 1];
            const isDuplicateHistory =
              Boolean(lastHistory) &&
              lastHistory.role === entry.role &&
              lastHistory.text.trim() === trimmedText &&
              lastHistory.call_id === currentCallId;
            if (!isDuplicateHistory) {
              nextHistory = [
                ...state.voiceHistoryMessages,
                {
                  role: entry.role,
                  text: entry.text,
                  timestamp: entry.timestamp || new Date().toISOString(),
                  call_id: currentCallId,
                },
              ];
            }
          }
          return {
            voiceTranscripts: nextVoiceTranscripts,
            voiceHistoryMessages: nextHistory,
          };
        });
        break;
      }
      case "screen_capture_state": {
        set({
          screenCaptureActive: event.data.active,
          screenCaptureTarget: event.data.target ?? null,
        });
        break;
      }
      case "usage": {
        set({ lastCallUsage: event.data });
        break;
      }
      case "conversation_updated": {
        const d = event.data;
        if (d.session_id === "voice_companion") {
          void get().loadVoiceHistory();
        }
        set((state) => {
          let nextMessages = state.messages;
          if (state.sessionId && state.sessionId === d.session_id) {
            if (d.user_message) {
              const userMsgId = `user-${d.request_id || nextRequestId()}`;
              const exists = state.messages.some((m) => m.id === userMsgId);
              if (!exists) {
                const userMsg: ChatMessage = {
                  id: userMsgId,
                  role: "user",
                  content: d.user_message,
                  streaming: false,
                  toolCalls: [],
                  approvals: [],
                };
                const assistantMsgId = d.request_id || nextRequestId();
                const assistantMsg: ChatMessage = {
                  id: assistantMsgId,
                  role: "assistant",
                  content: "",
                  streaming: true,
                  toolCalls: [],
                  approvals: [],
                };
                nextMessages = [...state.messages, userMsg, assistantMsg];
              }
            }
            if (d.assistant_message) {
              const reqId = d.request_id || event.request_id || undefined;
              const eventToolCalls =
                Array.isArray(d.tool_calls) && d.tool_calls.length > 0
                  ? d.tool_calls.map((tc, tcIdx) =>
                      mapToolCallRecord(tc, `tc-${reqId || "upd"}-${tcIdx}`, state.settings?.tools),
                    )
                  : [];
              const matched = reqId ? nextMessages.some((m) => m.id === reqId) : false;
              const hasStreaming = nextMessages.some((m) => m.role === "assistant" && m.streaming);
              const lastMsg = nextMessages[nextMessages.length - 1];
              const isDuplicateLastAssistant =
                Boolean(lastMsg) &&
                lastMsg.role === "assistant" &&
                (lastMsg.content.trim() === d.assistant_message.trim() ||
                  (Boolean(reqId) && lastMsg.id === reqId));
              if (matched || hasStreaming) {
                nextMessages = updateAssistantByRequest(nextMessages, reqId, (m) => ({
                  ...m,
                  content: d.assistant_message || m.content,
                  streaming: false,
                  toolCalls:
                    m.toolCalls.length > 0
                      ? m.toolCalls.map((tc) =>
                          tc.status === "running" ? { ...tc, status: "done" as const } : tc,
                        )
                      : eventToolCalls,
                }));
              } else if (isDuplicateLastAssistant) {
                nextMessages = nextMessages.map((m, idx) =>
                  idx === nextMessages.length - 1
                    ? {
                        ...m,
                        content: d.assistant_message || m.content,
                        streaming: false,
                        toolCalls:
                          m.toolCalls.length > 0
                            ? m.toolCalls.map((tc) =>
                                tc.status === "running" ? { ...tc, status: "done" as const } : tc,
                              )
                            : eventToolCalls,
                      }
                    : m,
                );
              } else {
                nextMessages = [
                  ...nextMessages,
                  {
                    id: reqId || nextRequestId(),
                    role: "assistant",
                    content: d.assistant_message,
                    streaming: false,
                    toolCalls: eventToolCalls,
                    approvals: [],
                  },
                ];
              }
            }
          }

          return {
            messages: nextMessages,
            conversations: state.conversations.map((c) =>
              c.session_id === d.session_id
                ? {
                    ...c,
                    title: d.title ?? c.title,
                    pinned: typeof d.pinned === "boolean" ? d.pinned : c.pinned,
                    turns: d.turns ?? c.turns,
                    updated_at: d.updated_at ?? c.updated_at,
                  }
                : c,
            ),
          };
        });
        void get().loadConversations({ trailing: true });
        break;
      }
      case "conversation_deleted": {
        const d = event.data;
        if (d.all) {
          set({
            conversations: [],
            transcripts: [],
            selectedTranscript: null,
            selectedConversation: null,
          });
          if (get().sessionId || get().resumedSessionId || get().resumeError) {
            void get().newSession({ preserveView: true });
          }
        } else if (d.session_ids && d.session_ids.length > 0) {
          const idSet = new Set(d.session_ids);
          set((state) => ({
            conversations: state.conversations.filter((c) => !idSet.has(c.session_id)),
            transcripts: state.transcripts.filter((t) => !idSet.has(t.session_id)),
            selectedTranscript:
              state.selectedTranscript && idSet.has(state.selectedTranscript.session_id)
                ? null
                : state.selectedTranscript,
            selectedConversation:
              state.selectedConversation && idSet.has(state.selectedConversation.sessionId)
                ? null
                : state.selectedConversation,
          }));
          const current = get().sessionId;
          const resumed = get().resumedSessionId;
          const resumeErr = get().resumeError;
          if (
            (current && idSet.has(current)) ||
            (resumed && idSet.has(resumed)) ||
            Boolean(resumeErr && d.session_ids.some((id) => resumeErr.includes(id)))
          ) {
            void get().newSession({ preserveView: true });
          }
        }
        void get().loadConversations({ trailing: true });
        void get().loadTranscripts({ trailing: true });
        void get().loadMemory({ trailing: true });
        break;
      }
      case "ui.navigate": {
        const d = event.data;
        if (d.open_command_palette) {
          set({ commandPaletteOpen: true });
          break;
        }
        if (d.view === "chat" && d.conversation_id) {
          const cid = d.conversation_id;
          const switching = get().sessionId !== cid;
          const needsLoad = switching || get().messages.length === 0;
          sessionEpoch += 1;
          set((state) => ({
            activeView: "chat",
            sessionId: cid,
            resumedSessionId: cid,
            selectedConversation: null,
            resumeError: null,
            messages: switching ? [] : state.messages,
          }));
          notifyChatFocus(cid);
          void get().loadConversations();
          if (needsLoad && activeClient?.isConnected) {
            const client = activeClient;
            void client
              .request("conversation.resume", { session_id: cid })
              .then((res) =>
                mapTranscriptMessages(res.session_id, res.messages ?? [], get().settings?.tools),
              )
              .catch(() =>
                client
                  .request("transcripts.get", { session_id: cid })
                  .then((res) =>
                    mapTranscriptMessages(
                      res.session_id,
                      res.messages ?? [],
                      get().settings?.tools,
                    ),
                  ),
              )
              .then((loaded) => {
                if (get().sessionId !== cid) return;
                set((state) => {
                  const hasStreaming = state.messages.some((m) => m.streaming);
                  if (hasStreaming) {
                    let tailStart = -1;
                    for (let i = state.messages.length - 1; i >= 0; i -= 1) {
                      if (state.messages[i].id.startsWith("user-voice-chat-")) {
                        tailStart = i;
                        break;
                      }
                    }
                    const activeTail =
                      tailStart >= 0
                        ? state.messages.slice(tailStart)
                        : state.messages.filter((m) => m.streaming);
                    return { messages: [...loaded, ...activeTail] };
                  }
                  if (state.messages.length === 0) {
                    return { messages: loaded };
                  }
                  return {};
                });
              })
              .catch(() => {});
          }
          break;
        }

        const targetView = d.view as AppView;
        set((state) => ({
          activeView: targetView,
          selectedConversation: targetView === "chat" ? null : state.selectedConversation,
        }));
        if (targetView !== "chat") {
          notifyChatFocus(null);
        } else {
          notifyChatFocus(get().sessionId);
        }
        if (targetView === "memory") {
          void get().loadMemory();
        } else if (targetView === "voice") {
          void get().loadVoiceHistory();
        } else if (targetView === "chat") {
          void get().loadConversations();
        } else if (targetView === "activity" && activeClient?.isConnected) {
          void activeClient
            .request("activity.list", { limit: 50 })
            .then((res) => set({ tasks: res.tasks ?? [] }))
            .catch(() => {});
        } else if (targetView === "settings") {
          void get().loadSettings();
        }
        break;
      }
      case "conversation_created": {
        const d = event.data;
        void get().loadConversations({ trailing: true });
        if (d.open_in_ui) {
          sessionEpoch += 1;
          const initialMessages: ChatMessage[] = d.initial_message
            ? [
                {
                  id: `created-${d.session_id}-0`,
                  role: "assistant",
                  content: d.initial_message,
                  streaming: false,
                  toolCalls: [],
                  approvals: [],
                },
              ]
            : [];
          writeStoredSessionId(d.session_id);
          set({
            activeView: "chat",
            sessionId: d.session_id,
            resumedSessionId: d.session_id,
            selectedConversation: null,
            resumeError: null,
            messages: initialMessages,
          });
          notifyChatFocus(d.session_id);
        }
        break;
      }
      case "memory.updated": {
        void get().loadMemory({ trailing: true });
        break;
      }
      case "error": {
        set((state) => ({
          lastError: event.data.message,
          messages: event.request_id
            ? updateAssistantByRequest(state.messages, event.request_id, (m) => ({
                ...m,
                streaming: false,
                error: event.data.message,
              }))
            : state.messages,
        }));
        break;
      }
    }
  },
}));
