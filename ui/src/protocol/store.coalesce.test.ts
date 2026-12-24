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
});
