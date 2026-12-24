import { afterEach, describe, expect, it } from "vitest";
import type { WebSocketLike } from "./client";
import { useCleaStore } from "./store";

class DeferredSocket implements WebSocketLike {
  readyState = 0;
  sent: Array<{ id: string; method: string; params?: Record<string, unknown> }> = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent<unknown>) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;

  send(data: string): void {
    const parsed = JSON.parse(data) as {
      frame_type?: string;
      id?: string;
      method?: string;
      params?: Record<string, unknown>;
    };
    if (parsed.frame_type === "request" && parsed.id && parsed.method) {
      this.sent.push({ id: parsed.id, method: parsed.method, params: parsed.params });
    }
  }

  close(): void {
    this.readyState = 3;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.(new Event("open"));
  }

  respond(id: string, result: unknown): void {
    this.onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({ frame_type: "response", id, ok: true, result }),
      }),
    );
  }

  respondError(id: string, error: string): void {
    this.onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({ frame_type: "response", id, ok: false, error }),
      }),
    );
  }

  emitEvent(event: string, data: unknown): void {
    this.onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({ frame_type: "event", event, data }),
      }),
    );
  }
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

describe("useCleaStore coalesceLoad trailing refresh", () => {
  afterEach(() => {
    useCleaStore.getState().disconnect();
  });

  it("coalesces duplicate mount loads while executing one trailing refresh on mid-flight memory.updated", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    // Clear initial connect startup RPCs
    sock.sent.length = 0;

    // Duplicate non-trailing mount calls coalesce to 1 RPC per endpoint
    const firstLoad = useCleaStore.getState().loadMemory();
    const dupLoad = useCleaStore.getState().loadMemory();
    await flushMicrotasks();

    const initialFactsReqs = sock.sent.filter((r) => r.method === "memory.facts");
    const initialGetReqs = sock.sent.filter((r) => r.method === "memory.get");
    expect(initialFactsReqs).toHaveLength(1);
    expect(initialGetReqs).toHaveLength(1);

    // While first load is STILL in flight, 3 rapid memory.updated events arrive
    sock.emitEvent("memory.updated", { reason: "fact_added_1" });
    sock.emitEvent("memory.updated", { reason: "fact_added_2" });
    sock.emitEvent("memory.updated", { reason: "fact_added_3" });
    await flushMicrotasks();

    // Still only 1 in-flight request per endpoint until the first settles
    expect(sock.sent.filter((r) => r.method === "memory.facts")).toHaveLength(1);

    // Resolve all first-wave RPCs with stale pre-mutation data
    for (const req of [...sock.sent]) {
      if (req.method === "memory.facts") {
        sock.respond(req.id, {
          sections: [
            {
              section: "Preferences",
              entries: [{ id: "f1", date: "2026-01-01", source: "stated", text: "Stale fact" }],
            },
          ],
          last_consolidated: null,
          failed_consolidation: null,
        });
      } else if (req.method === "memory.get") {
        sock.respond(req.id, { long_term: "stale", days: [] });
      } else if (req.method === "memory.episodes") {
        sock.respond(req.id, { episodes: [] });
      } else if (req.method === "memory.archive") {
        sock.respond(req.id, { entries: [], raw: "" });
      } else if (req.method === "memory.status") {
        sock.respond(req.id, { pending: [], failed: [] });
      }
    }
    await flushMicrotasks();

    // Exactly ONE trailing refresh wave must have fired per endpoint!
    const factsReqsAfter = sock.sent.filter((r) => r.method === "memory.facts");
    const getReqsAfter = sock.sent.filter((r) => r.method === "memory.get");
    expect(factsReqsAfter).toHaveLength(2);
    expect(getReqsAfter).toHaveLength(2);

    // Resolve second-wave RPCs with fresh post-mutation data
    const secondWave = sock.sent.slice(5);
    for (const req of secondWave) {
      if (req.method === "memory.facts") {
        sock.respond(req.id, {
          sections: [
            {
              section: "Preferences",
              entries: [{ id: "f2", date: "2026-01-02", source: "stated", text: "Fresh fact" }],
            },
          ],
          last_consolidated: null,
          failed_consolidation: null,
        });
      } else if (req.method === "memory.get") {
        sock.respond(req.id, { long_term: "fresh", days: [] });
      } else if (req.method === "memory.episodes") {
        sock.respond(req.id, { episodes: [] });
      } else if (req.method === "memory.archive") {
        sock.respond(req.id, { entries: [], raw: "" });
      } else if (req.method === "memory.status") {
        sock.respond(req.id, { pending: [], failed: [] });
      }
    }

    await Promise.all([firstLoad, dupLoad]);
    await flushMicrotasks();

    expect(useCleaStore.getState().memoryLongTerm).toBe("fresh");
    expect(useCleaStore.getState().memoryFacts?.[0]?.entries?.[0]?.text).toBe("Fresh fact");
  });

  it("executes a trailing conversations.list refresh when deleteConversation finishes mid-flight", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    // Wait for initial conversations.list to still be in flight
    const initialConvReq = sock.sent.find((r) => r.method === "conversations.list");
    expect(initialConvReq).toBeDefined();

    // User deletes a conversation while initial list is still in flight
    const delPromise = useCleaStore.getState().deleteConversation("sess-old");
    await flushMicrotasks();
    const delReq = sock.sent.find((r) => r.method === "conversation.delete");
    expect(delReq).toBeDefined();
    sock.respond(delReq!.id, { ok: true });
    await delPromise;
    await flushMicrotasks();

    // Now initial stale conversations.list resolves containing sess-old
    sock.respond(initialConvReq!.id, {
      conversations: [
        { session_id: "sess-old", title: "Old", turns: 1, date: "2026-01-01", last_time: "10:00" },
      ],
    });
    await flushMicrotasks();

    // Trailing conversations.list MUST fire so deleted conversation disappears
    const convReqs = sock.sent.filter((r) => r.method === "conversations.list");
    expect(convReqs).toHaveLength(2);
    sock.respond(convReqs[1].id, { conversations: [] });
    await flushMicrotasks();

    expect(useCleaStore.getState().conversations).toEqual([]);
  });

  it("executes a trailing conversations.list refresh when conversation_deleted event arrives mid-flight", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    const initialConvReq = sock.sent.find((r) => r.method === "conversations.list");
    expect(initialConvReq).toBeDefined();

    // Another window/client deletes a conversation while initial conversations.list is in flight
    sock.emitEvent("conversation_deleted", { session_ids: ["sess-remote"] });
    await flushMicrotasks();

    // Initial stale conversations.list resolves containing sess-remote
    sock.respond(initialConvReq!.id, {
      conversations: [
        {
          session_id: "sess-remote",
          title: "Remote",
          turns: 1,
          date: "2026-01-01",
          last_time: "10:00",
        },
      ],
    });
    await flushMicrotasks();

    // Trailing conversations.list MUST fire so sess-remote does not linger
    const convReqs = sock.sent.filter((r) => r.method === "conversations.list");
    expect(convReqs).toHaveLength(2);
    sock.respond(convReqs[1].id, { conversations: [] });
    await flushMicrotasks();

    expect(useCleaStore.getState().conversations).toEqual([]);
  });

  it("conversation_deleted optimistically updates transcripts/selections, refreshes memory+transcripts, and resets pinned/errored chat state", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    // Seed active/errored session, conversations, transcripts, and selected items
    useCleaStore.setState({
      sessionId: "sess-del",
      resumedSessionId: "sess-del",
      resumeError: "Conversation sess-del not found.",
      conversations: [
        {
          session_id: "sess-del",
          title: "To Delete",
          turns: 1,
          date: "2026-12-24",
          last_time: "19:26",
        },
        {
          session_id: "sess-keep",
          title: "Keep Me",
          turns: 2,
          date: "2026-12-24",
          last_time: "19:30",
        },
      ],
      transcripts: [
        {
          session_id: "sess-del",
          title: "To Delete",
          started_at: "2026-12-24T19:26:00Z",
          message_count: 2,
        },
        {
          session_id: "sess-keep",
          title: "Keep Me",
          started_at: "2026-12-24T19:30:00Z",
          message_count: 4,
        },
      ],
      selectedTranscript: {
        session_id: "sess-del",
        title: "To Delete",
        started_at: "2026-12-24T19:26:00Z",
        messages: [],
      },
      selectedConversation: {
        date: "2026-12-24",
        sessionId: "sess-del",
        title: "To Delete",
        turns: [],
      },
      memoryDays: ["2026-12-24"],
      selectedMemoryDay: "2026-12-24",
      memoryDailyContent: "## 19:26 (session `sess-del`)",
    });

    // Clear initial startup RPCs and start an in-flight loadTranscripts + loadMemory
    sock.sent.length = 0;
    const inflightTr = useCleaStore.getState().loadTranscripts();
    const inflightMem = useCleaStore.getState().loadMemory();
    await flushMicrotasks();

    // Emit conversation_deleted for sess-del
    sock.emitEvent("conversation_deleted", { session_ids: ["sess-del"], all: false });
    await flushMicrotasks();

    // Optimistic state updates happened immediately
    const st = useCleaStore.getState();
    expect(st.conversations.map((c) => c.session_id)).toEqual(["sess-keep"]);
    expect(st.transcripts.map((t) => t.session_id)).toEqual(["sess-keep"]);
    expect(st.selectedTranscript).toBeNull();
    expect(st.selectedConversation).toBeNull();
    // Pinned / errored chat state reset via newSession() without leaving resumeError stuck
    expect(st.resumeError).toBeNull();
    expect(st.resumedSessionId).toBeNull();
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);

    // Resolve first-wave in-flight transcripts.list & memory RPCs with stale pre-delete data
    const firstWave = [...sock.sent];
    for (const req of firstWave) {
      if (req.method === "transcripts.list") {
        sock.respond(req.id, {
          transcripts: [
            {
              session_id: "sess-del",
              title: "To Delete",
              started_at: "2026-12-24T19:26:00Z",
              message_count: 2,
            },
            {
              session_id: "sess-keep",
              title: "Keep Me",
              started_at: "2026-12-24T19:30:00Z",
              message_count: 4,
            },
          ],
        });
      } else if (req.method === "memory.get") {
        sock.respond(req.id, { long_term: "", days: ["2026-12-24"] });
      } else if (req.method === "memory.episodes") {
        sock.respond(req.id, { episodes: [] });
      } else if (req.method === "memory.facts") {
        sock.respond(req.id, { sections: [] });
      } else if (req.method === "memory.archive") {
        sock.respond(req.id, { entries: [], raw: "" });
      } else if (req.method === "memory.status") {
        sock.respond(req.id, { pending: [], failed: [] });
      } else if (req.method === "session.new") {
        sock.respond(req.id, { session_id: "sess-fresh" });
      }
    }
    await flushMicrotasks();

    // First-wave memory.get triggers memory.get_daily for 2026-12-24; resolve it
    for (const req of sock.sent.filter((r) => r.method === "memory.get_daily")) {
      sock.respond(req.id, { date: "2026-12-24", content: "stale daily" });
    }
    await flushMicrotasks();

    // Coalesced trailing refreshes MUST have fired for both transcripts.list and memory.get!
    const trReqs = sock.sent.filter((r) => r.method === "transcripts.list");
    const memReqs = sock.sent.filter((r) => r.method === "memory.get");
    expect(trReqs).toHaveLength(2);
    expect(memReqs).toHaveLength(2);

    // Resolve trailing refreshes with pruned post-delete data
    sock.respond(trReqs[1].id, {
      transcripts: [
        {
          session_id: "sess-keep",
          title: "Keep Me",
          started_at: "2026-12-24T19:30:00Z",
          message_count: 4,
        },
      ],
    });
    sock.respond(memReqs[1].id, { long_term: "", days: [] });
    for (const req of sock.sent) {
      if (req.method === "memory.episodes") sock.respond(req.id, { episodes: [] });
      if (req.method === "memory.facts") sock.respond(req.id, { sections: [] });
      if (req.method === "memory.archive") sock.respond(req.id, { entries: [], raw: "" });
      if (req.method === "memory.status") sock.respond(req.id, { pending: [], failed: [] });
    }
    await Promise.all([inflightTr, inflightMem]);
    await flushMicrotasks();

    const finalState = useCleaStore.getState();
    expect(finalState.transcripts.map((t) => t.session_id)).toEqual(["sess-keep"]);
    expect(finalState.memoryDays).toEqual([]);
    expect(finalState.selectedMemoryDay).toBeNull();
    expect(finalState.memoryDailyContent).toBe("");
    expect(finalState.sessionId).toBe("sess-fresh");
    expect(finalState.resumeError).toBeNull();
  });

  it("conversation_deleted with all=true resets when resumedSessionId or resumeError is set even if sessionId is null", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    useCleaStore.setState({
      sessionId: null,
      resumedSessionId: "sess-orphan",
      resumeError: "Conversation sess-orphan not found.",
      transcripts: [
        {
          session_id: "sess-orphan",
          title: "Orphan",
          started_at: "2026-12-24T19:26:00Z",
          message_count: 2,
        },
      ],
      selectedTranscript: {
        session_id: "sess-orphan",
        title: "Orphan",
        started_at: "2026-12-24T19:26:00Z",
        messages: [],
      },
    });
    sock.sent.length = 0;

    sock.emitEvent("conversation_deleted", { session_ids: [], all: true });
    await flushMicrotasks();

    const st = useCleaStore.getState();
    expect(st.conversations).toEqual([]);
    expect(st.transcripts).toEqual([]);
    expect(st.selectedTranscript).toBeNull();
    expect(st.resumedSessionId).toBeNull();
    expect(st.resumeError).toBeNull();
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);
    expect(sock.sent.some((r) => r.method === "transcripts.list")).toBe(true);
    expect(sock.sent.some((r) => r.method === "memory.get")).toBe(true);
  });

  it("clears stale pinned/errored chat state via newSession when deleteConversation or openConversation hits not found", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();

    // 1. deleteConversation hits "not found" on a session pinned in sessionId/resumedSessionId
    useCleaStore.setState({
      sessionId: "sess-ghost",
      resumedSessionId: "sess-ghost",
      resumeError: "Conversation sess-ghost not found.",
      conversations: [
        {
          session_id: "sess-ghost",
          title: "Ghost",
          turns: 1,
          date: "2026-12-24",
          last_time: "19:26",
        },
      ],
      transcripts: [
        {
          session_id: "sess-ghost",
          title: "Ghost",
          started_at: "2026-12-24T19:26:00Z",
          message_count: 2,
        },
      ],
    });
    sock.sent.length = 0;

    const delPromise = useCleaStore.getState().deleteConversation("sess-ghost", false);
    await flushMicrotasks();
    const delReq = sock.sent.find((r) => r.method === "conversation.delete");
    expect(delReq).toBeDefined();
    sock.respondError(delReq!.id, "Transcript for session sess-ghost not found.");
    await delPromise;
    await flushMicrotasks();

    const afterDel = useCleaStore.getState();
    expect(afterDel.conversations).toEqual([]);
    expect(afterDel.transcripts).toEqual([]);
    expect(afterDel.resumeError).toBeNull();
    expect(afterDel.lastError).toBeNull();
    expect(afterDel.resumedSessionId).toBeNull();
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);
    expect(sock.sent.some((r) => r.method === "transcripts.list")).toBe(true);
    expect(sock.sent.some((r) => r.method === "memory.get")).toBe(true);

    // Resolve step 1's in-flight coalesced loads before testing step 2
    for (const r of sock.sent) {
      if (r.method === "conversations.list") sock.respond(r.id, { conversations: [] });
      else if (r.method === "transcripts.list") sock.respond(r.id, { transcripts: [] });
      else if (r.method === "memory.get") sock.respond(r.id, { long_term: "", days: [] });
    }
    await flushMicrotasks();

    // 2. openConversation hits "not found" -> clears stale session instead of leaving resumeError stuck
    sock.sent.length = 0;
    const openPromise = useCleaStore.getState().openConversation({
      session_id: "sess-missing",
      title: "Missing",
      turns: 1,
      date: "2026-12-24",
      last_time: "19:26",
    });
    await flushMicrotasks();
    const resumeReq = sock.sent.find((r) => r.method === "conversation.resume");
    expect(resumeReq).toBeDefined();
    sock.respondError(resumeReq!.id, "Conversation sess-missing not found.");
    await openPromise;
    await flushMicrotasks();

    const afterOpen = useCleaStore.getState();
    expect(afterOpen.resumeError).toBeNull();
    expect(afterOpen.resumedSessionId).toBeNull();
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);
    expect(sock.sent.some((r) => r.method === "memory.get")).toBe(true);
  });

  it("preserves Memory view when deleting the active conversation, guards stale openConversation races, and prunes stale openTranscript on not found", async () => {
    const sock = new DeferredSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    await flushMicrotasks();
    sock.open();
    await flushMicrotasks();
    for (const r of sock.sent) {
      if (r.method === "conversations.list") sock.respond(r.id, { conversations: [] });
    }
    await flushMicrotasks();

    // 1. User is viewing Memory when deleting the currently active sessionId -> stays on Memory
    useCleaStore.setState({
      activeView: "memory",
      sessionId: "sess-active",
      resumedSessionId: "sess-active",
      conversations: [
        {
          session_id: "sess-active",
          title: "Active",
          turns: 1,
          date: "2026-12-24",
          last_time: "19:26",
        },
      ],
      transcripts: [
        {
          session_id: "sess-active",
          title: "Active",
          started_at: "2026-12-24T19:26:00Z",
          message_count: 2,
        },
      ],
    });
    sock.sent.length = 0;

    const delPromise = useCleaStore.getState().deleteConversation("sess-active", false);
    await flushMicrotasks();
    const delReq = sock.sent.find((r) => r.method === "conversation.delete");
    expect(delReq).toBeDefined();
    sock.respond(delReq!.id, {
      session_id: "sess-active",
      deleted: true,
      undo_window_seconds: 10,
    });
    await delPromise;
    await flushMicrotasks();

    expect(useCleaStore.getState().activeView).toBe("memory");
    expect(useCleaStore.getState().conversations).toEqual([]);
    expect(useCleaStore.getState().transcripts).toEqual([]);
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);
    expect(sock.sent.some((r) => r.method === "memory.get")).toBe(true);

    // Resolve step 1's in-flight coalesced loads so subsequent assertions observe fresh RPCs
    for (const r of sock.sent) {
      if (r.method === "conversations.list") sock.respond(r.id, { conversations: [] });
      else if (r.method === "transcripts.list") sock.respond(r.id, { transcripts: [] });
      else if (r.method === "memory.get") sock.respond(r.id, { long_term: "", days: [] });
    }
    await flushMicrotasks();

    // 2. Stale openConversation rejection after switching to newSession must not clobber fresh state
    sock.sent.length = 0;
    const staleOpen = useCleaStore.getState().openConversation({
      session_id: "sess-stale",
      title: "Stale",
      turns: 1,
      date: "2026-12-24",
      last_time: "19:26",
    });
    await flushMicrotasks();
    const staleResumeReq = sock.sent.find((r) => r.method === "conversation.resume");
    expect(staleResumeReq).toBeDefined();

    // User clicks New Chat before staleResumeReq fails
    const freshPromise = useCleaStore.getState().newSession();
    await flushMicrotasks();
    const newSessReq = sock.sent.find((r) => r.method === "session.new");
    expect(newSessReq).toBeDefined();
    sock.respond(newSessReq!.id, { session_id: "sess-brand-new" });
    await freshPromise;

    // Now the stale openConversation fails with a transient error
    sock.respondError(staleResumeReq!.id, "Temporary daemon timeout");
    await staleOpen;
    await flushMicrotasks();

    expect(useCleaStore.getState().sessionId).toBe("sess-brand-new");
    expect(useCleaStore.getState().resumeError).toBeNull();

    // 3. openTranscript hitting "not found" prunes stale row and triggers trailing refreshes
    useCleaStore.setState({
      transcripts: [
        {
          session_id: "sess-gone",
          title: "Gone",
          started_at: "2026-12-24T19:26:00Z",
          message_count: 2,
        },
      ],
      selectedTranscript: {
        session_id: "sess-gone",
        title: "Gone",
        started_at: "2026-12-24T19:26:00Z",
        messages: [],
      },
    });
    sock.sent.length = 0;

    const trPromise = useCleaStore.getState().openTranscript("sess-gone");
    await flushMicrotasks();
    const trReq = sock.sent.find((r) => r.method === "transcripts.get");
    expect(trReq).toBeDefined();
    sock.respondError(trReq!.id, "Transcript for session sess-gone not found.");
    await trPromise;
    await flushMicrotasks();

    expect(useCleaStore.getState().transcripts).toEqual([]);
    expect(useCleaStore.getState().selectedTranscript).toBeNull();
    expect(sock.sent.some((r) => r.method === "transcripts.list")).toBe(true);
    expect(sock.sent.some((r) => r.method === "conversations.list")).toBe(true);

    // 4. conversation_deleted single-session clears stuck resumeError referencing deleted session
    useCleaStore.setState({
      sessionId: null,
      resumedSessionId: null,
      resumeError: "Conversation sess-errored not found.",
    });
    sock.sent.length = 0;
    sock.emitEvent("conversation_deleted", { session_ids: ["sess-errored"], all: false });
    await flushMicrotasks();

    expect(useCleaStore.getState().resumeError).toBeNull();
    expect(sock.sent.some((r) => r.method === "session.new")).toBe(true);
  });
});
