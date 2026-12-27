import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WebSocketLike } from "./client";
import {
  canSteerHarnessRun,
  flushCommandOutputQueue,
  isTerminalHarnessStatus,
  MAX_COMMAND_BUFFER_BYTES,
  setHarnessClient,
  useHarnessStore,
} from "./harnessStore";
import {
  formatSshWorkspaceUri,
  isSshWorkspaceUri,
  parseSshWorkspaceUri,
  workspaceBasename,
} from "@/features/harness/harnessHelpers";
import { useCleaStore } from "./store";
import type { HarnessRunSummary, HarnessTimelineItem } from "./types";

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
    this.onclose?.(new CloseEvent("close", { code: 1006 }));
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

function makeRun(overrides: Partial<HarnessRunSummary> = {}): HarnessRunSummary {
  return {
    run_id: "run-1",
    title: "Inspect workspace",
    status: "running",
    interaction_mode: "execute",
    permission_mode: "supervised",
    model_route: "auto",
    provider_route: "local",
    workspace_path: "/repo/demo",
    branch_name: "feat/demo",
    goal: "Inspect workspace and summarize",
    steps_taken: 2,
    max_steps: 12,
    goal_verified: null,
    verification_scope: "dispatch_only",
    input_tokens: 2664,
    output_tokens: 310,
    cloud_tokens: 0,
    latest_seq: 10,
    ...overrides,
  };
}

function makeItem(overrides: Partial<HarnessTimelineItem> = {}): HarnessTimelineItem {
  return {
    item_id: "item-1",
    kind: "tool_call",
    seq: 1,
    status: "completed",
    title: "ui_snapshot",
    text: "Captured 12 elements",
    ...overrides,
  };
}

describe("useHarnessStore", () => {
  beforeEach(() => {
    useHarnessStore.getState().reset();
  });

  afterEach(() => {
    useCleaStore.getState().disconnect();
    useHarnessStore.getState().reset();
    setHarnessClient(null);
    vi.restoreAllMocks();
  });

  it("normalizes shell snapshot and openRun (latest 80 items) with pending approvals and token budget", async () => {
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
    sock.sent.length = 0;

    const shellPromise = useHarnessStore.getState().loadShellSnapshot();
    await flushMicrotasks();
    const shellReq = sock.sent.find((r) => r.method === "harness.shell_snapshot");
    expect(shellReq).toBeDefined();
    sock.respond(shellReq!.id, {
      ok: true,
      global_seq: 25,
      runs: [
        makeRun({ run_id: "run-1", latest_seq: 10 }),
        makeRun({ run_id: "run-2", status: "succeeded", goal_verified: true, latest_seq: 25 }),
      ],
    });
    await shellPromise;

    const afterShell = useHarnessStore.getState();
    expect(afterShell.runOrder).toEqual(["run-1", "run-2"]);
    expect(afterShell.globalSeq).toBe(25);
    expect(afterShell.lastSeqByRun["run-1"]).toBe(10);
    expect(afterShell.lastSeqByRun["run-2"]).toBe(25);

    const openPromise = useHarnessStore.getState().openRun("run-1");
    await flushMicrotasks();
    const snapReq = sock.sent.find((r) => r.method === "harness.run_snapshot");
    expect(snapReq?.params).toEqual({ run_id: "run-1", limit: 80 });

    sock.respond(snapReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-1", status: "awaiting_approval", latest_seq: 12 }),
      items: [
        makeItem({ item_id: "item-11", seq: 11, kind: "uia_action", title: "ui_act" }),
        makeItem({ item_id: "item-10", seq: 10, kind: "user_goal", title: "Goal" }),
      ],
      snapshot_seq: 12,
      has_older: true,
      next_before_seq: 10,
      token_budget: {
        input_tokens: 3056,
        output_tokens: 420,
        cloud_tokens: 0,
        local_ceiling_tokens: 12288,
        local_context_window: 16384,
      },
      artifacts: {
        latest_ui_snapshot: {
          window_title: "Editor",
          transport: "uia",
          element_count: 14,
        },
      },
      pending_approvals: [
        {
          approval_id: "appr-9",
          item_id: "item-12",
          tool: "manage_file",
          arguments: { action: "delete", path: "old.txt" },
          risk_level: "destructive",
          timeout_seconds: 120,
        },
      ],
    });
    await openPromise;

    const st = useHarnessStore.getState();
    expect(st.activeRunId).toBe("run-1");
    expect(st.itemIdsByRun["run-1"]).toEqual(["item-10", "item-11"]);
    expect(st.itemsById["item-10"]?.kind).toBe("user_goal");
    expect(st.hasOlderByRun["run-1"]).toBe(true);
    expect(st.nextBeforeSeqByRun["run-1"]).toBe(10);
    expect(st.historyStatusByRun["run-1"]).toBe("idle");
    expect(st.lastSeqByRun["run-1"]).toBe(12);
    expect(st.tokenBudgetByRun["run-1"]?.input_tokens).toBe(3056);
    expect(st.pendingApprovalsByRun["run-1"]).toHaveLength(1);
    expect(st.pendingApprovalsByRun["run-1"][0]?.riskLevel).toBe("destructive");
  });

  it("handles upward next_before_seq pagination across idle, loading, error, and retry", async () => {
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
    sock.sent.length = 0;

    useHarnessStore.setState({
      activeRunId: "run-1",
      runsById: { "run-1": makeRun() },
      runOrder: ["run-1"],
      itemsById: { "item-5": makeItem({ item_id: "item-5", seq: 5 }) },
      itemIdsByRun: { "run-1": ["item-5"] },
      hasOlderByRun: { "run-1": true },
      nextBeforeSeqByRun: { "run-1": 5 },
      historyStatusByRun: { "run-1": "idle" },
    });

    // First attempt fails -> transitions idle -> loading -> error while retaining cursor
    const failPromise = useHarnessStore.getState().loadOlderHistory("run-1");
    await flushMicrotasks();
    expect(useHarnessStore.getState().historyStatusByRun["run-1"]).toBe("loading");

    // Concurrent call while loading is ignored
    void useHarnessStore.getState().loadOlderHistory("run-1");
    await flushMicrotasks();
    const pageReqs = sock.sent.filter((r) => r.method === "harness.run_history_page");
    expect(pageReqs).toHaveLength(1);
    expect(pageReqs[0]?.params).toEqual({ run_id: "run-1", before_seq: 5, limit: 50 });

    sock.respondError(pageReqs[0]!.id, "Temporary SQLite busy");
    await failPromise;
    expect(useHarnessStore.getState().historyStatusByRun["run-1"]).toBe("error");
    expect(useHarnessStore.getState().historyErrorByRun["run-1"]).toContain("SQLite busy");
    expect(useHarnessStore.getState().nextBeforeSeqByRun["run-1"]).toBe(5);

    // Retry succeeds -> prepends older items and returns to idle
    const retryPromise = useHarnessStore.getState().loadOlderHistory("run-1");
    await flushMicrotasks();
    const retryReq = sock.sent.filter((r) => r.method === "harness.run_history_page")[1];
    expect(retryReq?.params).toEqual({ run_id: "run-1", before_seq: 5, limit: 50 });

    sock.respond(retryReq!.id, {
      ok: true,
      run_id: "run-1",
      items: [
        makeItem({ item_id: "item-1", seq: 1, kind: "user_goal" }),
        makeItem({ item_id: "item-2", seq: 2, kind: "plan" }),
      ],
      has_older: false,
      next_before_seq: null,
    });
    await retryPromise;

    const st = useHarnessStore.getState();
    expect(st.historyStatusByRun["run-1"]).toBe("idle");
    expect(st.historyErrorByRun["run-1"]).toBeNull();
    expect(st.hasOlderByRun["run-1"]).toBe(false);
    expect(st.nextBeforeSeqByRun["run-1"]).toBeNull();
    expect(st.itemIdsByRun["run-1"]).toEqual(["item-1", "item-2", "item-5"]);
  });

  it("batches harness.command_output via requestAnimationFrame and enforces ring-buffer cap", () => {
    const rafCallbacks: FrameRequestCallback[] = [];
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      rafCallbacks.push(cb);
      return rafCallbacks.length;
    });
    vi.stubGlobal("cancelAnimationFrame", vi.fn());

    const storeUpdates = vi.fn();
    const unsub = useHarnessStore.subscribe(storeUpdates);

    // Emit 3 bursts in the same frame
    for (const chunk of ["line 1\n", "line 2\n", "err 3\n"]) {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.command_output",
        data: {
          run_id: "run-1",
          item_id: "cmd-1",
          stream: chunk.startsWith("err") ? "stderr" : "stdout",
          chunk,
          truncated: false,
        },
      });
    }

    // Only 1 rAF scheduled and zero store mutations before the frame fires
    expect(rafCallbacks).toHaveLength(1);
    expect(storeUpdates).not.toHaveBeenCalled();

    // Flush the frame -> exactly 1 batched store update containing all 3 chunks
    rafCallbacks[0]!(16);
    expect(storeUpdates).toHaveBeenCalledTimes(1);
    const buf = useHarnessStore.getState().commandChunksByItem["cmd-1"];
    expect(buf?.chunks).toEqual([
      { stream: "stdout", chunk: "line 1\n" },
      { stream: "stdout", chunk: "line 2\n" },
      { stream: "stderr", chunk: "err 3\n" },
    ]);
    expect(buf?.truncated).toBe(false);

    // Ring-buffer cap enforcement (> 256 KiB trims oldest chunks and sets truncated=true)
    const bigChunk = "x".repeat(140 * 1024);
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.command_output",
      data: { run_id: "run-1", item_id: "cmd-1", stream: "stdout", chunk: bigChunk },
    });
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.command_output",
      data: { run_id: "run-1", item_id: "cmd-1", stream: "stdout", chunk: bigChunk },
    });
    flushCommandOutputQueue();

    const trimmed = useHarnessStore.getState().commandChunksByItem["cmd-1"];
    expect(trimmed?.truncated).toBe(true);
    expect(trimmed!.totalBytes).toBeLessThanOrEqual(MAX_COMMAND_BUFFER_BYTES);
    unsub();
  });

  it("preserves sibling item references on harness.item_delta and keeps useCleaStore untouched", () => {
    const itemA = makeItem({ item_id: "item-a", seq: 1, text: "A" });
    const itemB = makeItem({ item_id: "item-b", seq: 2, kind: "reasoning", text: "Think" });
    const itemC = makeItem({ item_id: "item-c", seq: 3, text: "C" });
    useHarnessStore.setState({
      itemsById: { "item-a": itemA, "item-b": itemB, "item-c": itemC },
      itemIdsByRun: { "run-1": ["item-a", "item-b", "item-c"] },
    });

    const cleaStoreSpy = vi.fn();
    const unsubClea = useCleaStore.subscribe(cleaStoreSpy);
    const prevIdsRef = useHarnessStore.getState().itemIdsByRun["run-1"];

    // Dispatch through useCleaStore.applyEvent bridge
    useCleaStore.getState().applyEvent({
      frame_type: "event",
      event: "harness.item_delta",
      data: {
        run_id: "run-1",
        seq: 4,
        item_id: "item-b",
        field: "text",
        delta: "ing...",
      },
    });

    expect(cleaStoreSpy).not.toHaveBeenCalled();
    const state = useHarnessStore.getState();
    expect(state.itemsById["item-b"]?.text).toBe("Thinking...");
    expect(state.itemsById["item-a"]).toBe(itemA);
    expect(state.itemsById["item-c"]).toBe(itemC);
    expect(state.itemIdsByRun["run-1"]).toBe(prevIdsRef);
    expect(state.lastSeqByRun["run-1"]).toBe(4);
    unsubClea();
  });

  it("guards setRunMode against terminal runs and forwards harness.* events + resyncs on reconnect", async () => {
    const sockets: DeferredSocket[] = [];
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => {
        const s = new DeferredSocket();
        sockets.push(s);
        return s;
      },
    });
    await flushMicrotasks();
    const sock1 = sockets[0]!;
    sock1.open();
    await flushMicrotasks();
    sock1.sent.length = 0;

    // Seed active run + terminal run and mark shell loaded
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-live",
      runsById: {
        "run-live": makeRun({ run_id: "run-live", status: "running", latest_seq: 11 }),
        "run-done": makeRun({ run_id: "run-done", status: "succeeded", latest_seq: 5 }),
      },
      runOrder: ["run-live", "run-done"],
      lastSeqByRun: { "run-live": 11, "run-done": 5 },
    });

    // Terminal run mode update MUST be blocked without sending RPC
    const blocked = await useHarnessStore
      .getState()
      .setRunMode("run-done", { interaction_mode: "plan" });
    expect(blocked).toBe(false);
    expect(sock1.sent.filter((r) => r.method === "harness.run_set_mode")).toHaveLength(0);

    // Incoming WS harness.* event forwards cleanly without mutating useCleaStore
    const cleaSpy = vi.fn();
    const unsubClea = useCleaStore.subscribe(cleaSpy);
    sock1.emitEvent("harness.run_updated", {
      run_id: "run-live",
      seq: 14,
      steps_taken: 4,
    });
    expect(cleaSpy).not.toHaveBeenCalled();
    expect(useHarnessStore.getState().lastSeqByRun["run-live"]).toBe(14);
    expect(useHarnessStore.getState().runsById["run-live"]?.steps_taken).toBe(4);
    unsubClea();

    // Simulate reconnect -> records after_sequence cursor (14) and resyncs shell + active run
    useCleaStore.getState().retryNow();
    await flushMicrotasks();
    const sock2 = sockets[1]!;
    sock2.open();
    await flushMicrotasks();

    const shellReq = sock2.sent.find((r) => r.method === "harness.shell_snapshot");
    expect(shellReq).toBeDefined();
    expect(useHarnessStore.getState().resyncAfterSeqByRun["run-live"]).toBe(14);
    expect(useHarnessStore.getState().reconnectResyncCount).toBe(1);

    sock2.respond(shellReq!.id, {
      ok: true,
      global_seq: 20,
      runs: [makeRun({ run_id: "run-live", status: "running", steps_taken: 5, latest_seq: 18 })],
    });
    await flushMicrotasks();

    const snapReq = sock2.sent.find((r) => r.method === "harness.run_snapshot");
    expect(snapReq?.params).toEqual({ run_id: "run-live", limit: 80 });
    sock2.respond(snapReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-live", status: "running", steps_taken: 5, latest_seq: 18 }),
      items: [makeItem({ item_id: "item-18", seq: 18, text: "Recovered after reconnect" })],
      snapshot_seq: 18,
      has_older: false,
      next_before_seq: null,
      pending_approvals: [],
    });
    await flushMicrotasks();

    expect(useHarnessStore.getState().lastSeqByRun["run-live"]).toBe(18);
    expect(useHarnessStore.getState().itemsById["item-18"]?.text).toBe("Recovered after reconnect");
  });

  it("defers initial loadShellSnapshot until connect, preserves in-flight live items in openRun, and clears pending approvals on terminal run_updated", async () => {
    const sock = new DeferredSocket();
    // Called before WS connects -> queued for initial connect without bumping reconnectResyncCount
    await useHarnessStore.getState().loadShellSnapshot();
    expect(useHarnessStore.getState().shellLoaded).toBe(false);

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

    const shellReq = sock.sent.find((r) => r.method === "harness.shell_snapshot");
    expect(shellReq).toBeDefined();
    expect(useHarnessStore.getState().reconnectResyncCount).toBe(0);
    sock.respond(shellReq!.id, {
      ok: true,
      global_seq: 10,
      runs: [makeRun({ run_id: "run-race", status: "running", latest_seq: 10 })],
    });
    await flushMicrotasks();
    expect(useHarnessStore.getState().shellLoaded).toBe(true);

    // Trigger openRun while a newer live item (seq 15) arrives before snapshot (seq 12) returns
    const openPromise = useHarnessStore.getState().openRun("run-race");
    await flushMicrotasks();
    const snapReq = sock.sent.find((r) => r.method === "harness.run_snapshot");
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.item_updated",
      data: {
        run_id: "run-race",
        seq: 15,
        item: makeItem({ item_id: "item-live-15", seq: 15, text: "In-flight live item" }),
      },
    });
    sock.respond(snapReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-race", status: "awaiting_approval", latest_seq: 12 }),
      items: [makeItem({ item_id: "item-snap-10", seq: 10, text: "Snapshot item" })],
      snapshot_seq: 12,
      has_older: false,
      next_before_seq: null,
      pending_approvals: [
        {
          approval_id: "appr-stale",
          item_id: "item-12",
          tool: "manage_file",
          arguments: { action: "write" },
          risk_level: "reversible",
          timeout_seconds: 60,
        },
      ],
    });
    await openPromise;

    expect(useHarnessStore.getState().itemIdsByRun["run-race"]).toEqual([
      "item-snap-10",
      "item-live-15",
    ]);
    expect(useHarnessStore.getState().pendingApprovalsByRun["run-race"]).toHaveLength(1);

    // Terminal harness.run_updated clears stale pending approvals and falls back title safely
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.run_updated",
      data: {
        run_id: "run-race",
        seq: 16,
        status: "cancelled",
        summary: "",
      },
    });
    expect(useHarnessStore.getState().pendingApprovalsByRun["run-race"]).toHaveLength(0);
    expect(useHarnessStore.getState().runsById["run-race"]?.title).toBe("Inspect workspace");
  });

  it("preserves live approvals, newer run status, streaming delta items, and same-run selectedItemId during openRun; keeps first_seq order in loadOlderHistory", async () => {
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
    sock.sent.length = 0;

    // Seed active run with selectedItemId before a reconnect-triggered openRun
    useHarnessStore.setState({
      activeRunId: "run-sync",
      selectedItemId: "item-10",
      runsById: { "run-sync": makeRun({ run_id: "run-sync", status: "running", latest_seq: 10 }) },
      runOrder: ["run-sync"],
      lastSeqByRun: { "run-sync": 10 },
    });

    const openPromise = useHarnessStore.getState().openRun("run-sync");
    await flushMicrotasks();
    const snapReq = sock.sent.find((r) => r.method === "harness.run_snapshot");

    // While snapshot (seq 10) is in flight:
    // 1. Live streaming delta at seq 10 creates an active streaming item
    // 2. Empty delta for unknown item must NOT create a ghost row
    // 3. Live approval_requested arrives at seq 12
    // 4. Live run_updated advances steps_taken=7 at seq 13
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.item_delta",
      data: {
        run_id: "run-sync",
        seq: 10,
        item_id: "stream-live",
        field: "text",
        delta: "Streaming...",
      },
    });
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.item_delta",
      data: { run_id: "run-sync", seq: 10, item_id: "ghost-empty", field: "text", delta: "" },
    });
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.approval_requested",
      data: {
        run_id: "run-sync",
        seq: 12,
        approval_id: "appr-live-12",
        item_id: "item-appr-12",
        tool: "manage_file",
        arguments: { path: "a.txt" },
        risk_level: "reversible",
        timeout_seconds: 120,
      },
    });
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.run_updated",
      data: {
        run_id: "run-sync",
        seq: 13,
        status: "awaiting_approval",
        steps_taken: 7,
      },
    });

    // Older snapshot (snapshot_seq=10) resolves
    sock.respond(snapReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-sync", status: "running", steps_taken: 4, latest_seq: 10 }),
      items: [makeItem({ item_id: "item-10", seq: 10, text: "Step 10" })],
      snapshot_seq: 10,
      has_older: true,
      next_before_seq: 10,
      pending_approvals: [],
    });
    await openPromise;

    const afterOpen = useHarnessStore.getState();
    expect(afterOpen.selectedItemId).toBe("item-10");
    expect(afterOpen.itemsById["ghost-empty"]).toBeUndefined();
    expect(afterOpen.itemIdsByRun["run-sync"]).toEqual(["item-10", "stream-live"]);
    expect(afterOpen.pendingApprovalsByRun["run-sync"].map((a) => a.approvalId)).toEqual([
      "appr-live-12",
    ]);
    expect(afterOpen.runsById["run-sync"]?.steps_taken).toBe(7);
    expect(afterOpen.runsById["run-sync"]?.status).toBe("awaiting_approval");

    // loadOlderHistory prepends older items in backend first_seq order even when an older item
    // (plan-1, created before seq 10) was updated later at seq 15
    const olderPromise = useHarnessStore.getState().loadOlderHistory("run-sync");
    await flushMicrotasks();
    const pageReq = sock.sent.find((r) => r.method === "harness.run_history_page");
    sock.respond(pageReq!.id, {
      ok: true,
      run_id: "run-sync",
      items: [
        makeItem({ item_id: "goal-1", seq: 1, kind: "user_goal" }),
        makeItem({ item_id: "plan-1", seq: 15, kind: "plan", text: "Updated plan" }),
      ],
      has_older: false,
      next_before_seq: null,
    });
    await olderPromise;

    expect(useHarnessStore.getState().itemIdsByRun["run-sync"]).toEqual([
      "goal-1",
      "plan-1",
      "item-10",
      "stream-live",
    ]);

    // Unresolved approveRun resets status from submitting back to pending with actionError
    const approvePromise = useHarnessStore
      .getState()
      .approveRun("run-sync", "appr-live-12", "allow", "once");
    await flushMicrotasks();
    expect(useHarnessStore.getState().pendingApprovalsByRun["run-sync"][0]?.status).toBe(
      "submitting",
    );
    const approveReq = sock.sent.find((r) => r.method === "harness.run_approve");
    sock.respond(approveReq!.id, {
      ok: true,
      run_id: "run-sync",
      approval_id: "appr-live-12",
      decision: "allow",
      resolved: false,
    });
    const resolved = await approvePromise;
    expect(resolved).toBe(false);
    expect(useHarnessStore.getState().pendingApprovalsByRun["run-sync"][0]?.status).toBe("pending");
    expect(useHarnessStore.getState().actionError).toContain("could not be resolved");
  });

  it("retries failed initial loadShellSnapshot automatically on reconnect", async () => {
    const sockets: DeferredSocket[] = [];
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => {
        const s = new DeferredSocket();
        sockets.push(s);
        return s;
      },
    });
    await flushMicrotasks();
    const sock1 = sockets[0]!;
    sock1.open();
    await flushMicrotasks();
    sock1.sent.length = 0;

    // Initial shell load fails with error -> shellLoaded stays false, shellError set
    const failLoad = useHarnessStore.getState().loadShellSnapshot();
    await flushMicrotasks();
    const firstShellReq = sock1.sent.find((r) => r.method === "harness.shell_snapshot");
    sock1.respondError(firstShellReq!.id, "Temporary daemon startup error");
    await failLoad;
    expect(useHarnessStore.getState().shellLoaded).toBe(false);
    expect(useHarnessStore.getState().shellError).toContain("startup error");

    // Reconnect retries loadShellSnapshot automatically
    useCleaStore.getState().retryNow();
    await flushMicrotasks();
    const sock2 = sockets[1]!;
    sock2.open();
    await flushMicrotasks();
    const retryShellReq = sock2.sent.find((r) => r.method === "harness.shell_snapshot");
    expect(retryShellReq).toBeDefined();
    sock2.respond(retryShellReq!.id, {
      ok: true,
      global_seq: 3,
      runs: [makeRun({ run_id: "run-recovered", latest_seq: 3 })],
    });
    await flushMicrotasks();
    expect(useHarnessStore.getState().shellLoaded).toBe(true);
    expect(useHarnessStore.getState().shellError).toBeNull();
    expect(useHarnessStore.getState().runOrder).toEqual(["run-recovered"]);
  });

  it("hydrates projects & adapters from shell_snapshot, manages project CRUD, supports adapter/attachments in createRun & external CLI follow-up steerRun, and deduplicates ensureRunSnapshot", async () => {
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
    sock.sent.length = 0;

    // 1. Hydrate projects & adapters from shell_snapshot
    const shellPromise = useHarnessStore.getState().loadShellSnapshot();
    await flushMicrotasks();
    const shellReq = sock.sent.find((r) => r.method === "harness.shell_snapshot");
    sock.respond(shellReq!.id, {
      ok: true,
      global_seq: 5,
      runs: [
        makeRun({
          run_id: "run-cli",
          adapter: "claude_code",
          status: "succeeded",
          latest_seq: 4,
        }),
        makeRun({
          run_id: "run-local",
          adapter: "clea_local",
          status: "succeeded",
          latest_seq: 5,
        }),
      ],
      projects: [
        { project_id: "p1", name: "Clea", path: "/repo/clea" },
        { project_id: "p2", name: "Docs", path: "/repo/docs" },
      ],
      adapters: [
        { adapter: "clea_local", label: "Clea Local", command: "qwen3.5:4b", available: true },
        { adapter: "claude_code", label: "Claude Code", command: "claude", available: true },
      ],
    });
    await shellPromise;

    expect(useHarnessStore.getState().projects).toHaveLength(2);
    expect(useHarnessStore.getState().adapters).toHaveLength(2);
    expect(useHarnessStore.getState().activeProjectPath).toBe("/repo/clea");

    // 2. addProject & removeProject
    const addPromise = useHarnessStore.getState().addProject("/repo/new", "New Repo");
    await flushMicrotasks();
    const addReq = sock.sent.find((r) => r.method === "harness.project_add");
    expect(addReq?.params).toEqual({ path: "/repo/new", name: "New Repo" });
    sock.respond(addReq!.id, {
      ok: true,
      project: { project_id: "p3", name: "New Repo", path: "/repo/new" },
    });
    await addPromise;
    expect(useHarnessStore.getState().activeProjectPath).toBe("/repo/new");
    expect(useHarnessStore.getState().projects.map((p) => p.project_id)).toEqual([
      "p3",
      "p1",
      "p2",
    ]);

    const removePromise = useHarnessStore.getState().removeProject("p3");
    await flushMicrotasks();
    const rmReq = sock.sent.find((r) => r.method === "harness.project_remove");
    expect(rmReq?.params).toEqual({ project_id: "p3" });
    sock.respond(rmReq!.id, { ok: true, project_id: "p3", removed: true });
    await removePromise;
    expect(useHarnessStore.getState().activeProjectPath).toBe("/repo/clea");

    // 3. steerRun allows follow-up prompt + attachments on completed external CLI run,
    //    but still blocks terminal clea_local run
    const blockedLocal = await useHarnessStore
      .getState()
      .steerRun("run-local", "Should be blocked");
    expect(blockedLocal).toBe(false);

    const steerPromise = useHarnessStore.getState().steerRun("run-cli", "Continue with tests", [
      {
        name: "notes.md",
        mime_type: "text/markdown",
        size_bytes: 24,
        content_preview: "# Notes",
      },
    ]);
    await flushMicrotasks();
    const steerReq = sock.sent.find((r) => r.method === "harness.run_steer");
    expect(steerReq?.params).toEqual({
      run_id: "run-cli",
      instruction: "Continue with tests",
      attachments: [
        {
          name: "notes.md",
          mime_type: "text/markdown",
          size_bytes: 24,
          content_preview: "# Notes",
        },
      ],
    });
    sock.respond(steerReq!.id, { ok: true, run_id: "run-cli", accepted: true, message: "Resumed" });
    expect(await steerPromise).toBe(true);

    // 4. createRun passes adapter + attachments
    const createPromise = useHarnessStore.getState().createRun({
      goal: "Check auth module",
      adapter: "claude_code",
      attachments: [{ name: "spec.txt", mime_type: "text/plain", size_bytes: 12 }],
    });
    await flushMicrotasks();
    const createReq = sock.sent.find((r) => r.method === "harness.run_create");
    expect(createReq?.params).toMatchObject({
      goal: "Check auth module",
      adapter: "claude_code",
      workspace_path: "/repo/clea",
      attachments: [{ name: "spec.txt", mime_type: "text/plain", size_bytes: 12 }],
    });
    sock.respond(createReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-created", adapter: "claude_code", latest_seq: 1 }),
    });
    await createPromise;

    // 5. ensureRunSnapshot deduplicates concurrent calls (no stampede)
    sock.sent.length = 0;
    const pA = useHarnessStore.getState().ensureRunSnapshot("run-cli");
    const pB = useHarnessStore.getState().ensureRunSnapshot("run-cli");
    await flushMicrotasks();
    const snapReqs = sock.sent.filter((r) => r.method === "harness.run_snapshot");
    expect(snapReqs).toHaveLength(1);
    sock.respond(snapReqs[0]!.id, {
      ok: true,
      run: makeRun({ run_id: "run-cli", adapter: "claude_code", status: "succeeded" }),
      items: [makeItem({ item_id: "it-cli-1", seq: 1 })],
      snapshot_seq: 4,
      has_older: false,
      next_before_seq: null,
      pending_approvals: [],
    });
    await Promise.all([pA, pB]);

    // Second call after hydration is a no-op
    await useHarnessStore.getState().ensureRunSnapshot("run-cli");
    expect(sock.sent.filter((r) => r.method === "harness.run_snapshot")).toHaveLength(1);
    expect(useHarnessStore.getState().itemIdsByRun["run-cli"]).toEqual(["it-cli-1"]);
  });

  it("defaults maxSteps to 35 for clea_local, omits max_steps for external CLIs, forwards ssh_host/remote_path, and handles paused status and SSH URIs", async () => {
    expect(useHarnessStore.getState().draft.maxSteps).toBe(35);
    expect(isTerminalHarnessStatus("paused")).toBe(false);
    expect(canSteerHarnessRun(makeRun({ adapter: "clea_local", status: "paused" }))).toBe(true);

    expect(isSshWorkspaceUri("ssh://devbox/home/dev/repo")).toBe(true);
    expect(isSshWorkspaceUri("/local/repo")).toBe(false);
    expect(parseSshWorkspaceUri("ssh://devbox/home/dev/repo")).toEqual({
      host: "devbox",
      remotePath: "/home/dev/repo",
    });
    expect(parseSshWorkspaceUri("ssh://devbox/~/repo")).toEqual({
      host: "devbox",
      remotePath: "~/repo",
    });
    expect(formatSshWorkspaceUri("devbox", "/home/dev/repo")).toBe("ssh://devbox/home/dev/repo");
    expect(workspaceBasename("ssh://devbox/home/dev/repo")).toBe("devbox:repo");
    expect(workspaceBasename("ssh://devbox")).toBe("devbox");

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
    sock.sent.length = 0;

    // 1. clea_local sends max_steps: 35
    const localPromise = useHarnessStore.getState().createRun({
      goal: "Local task",
      adapter: "clea_local",
    });
    await flushMicrotasks();
    const localReq = sock.sent.find((r) => r.method === "harness.run_create");
    expect(localReq?.params?.max_steps).toBe(35);
    sock.respond(localReq!.id, {
      ok: true,
      run: makeRun({ run_id: "run-loc", adapter: "clea_local", max_steps: 35, latest_seq: 1 }),
    });
    await localPromise;

    // 2. antigravity_ssh omits max_steps and forwards ssh_host + remote_path
    sock.sent.length = 0;
    const sshPromise = useHarnessStore.getState().createRun({
      goal: "Remote task",
      adapter: "antigravity_ssh",
      workspace_path: "ssh://devbox/home/dev/repo",
      ssh_host: "devbox",
      remote_path: "/home/dev/repo",
    });
    await flushMicrotasks();
    const sshReq = sock.sent.find((r) => r.method === "harness.run_create");
    expect(sshReq?.params?.max_steps).toBeUndefined();
    expect(sshReq?.params?.ssh_host).toBe("devbox");
    expect(sshReq?.params?.remote_path).toBe("/home/dev/repo");
    expect(sshReq?.params?.workspace_path).toBe("ssh://devbox/home/dev/repo");
    sock.respond(sshReq!.id, {
      ok: true,
      run: makeRun({
        run_id: "run-ssh",
        adapter: "antigravity_ssh",
        max_steps: 0,
        latest_seq: 1,
      }),
    });
    await sshPromise;

    // 3. chat.send wires source: "harness_commander" when provided
    sock.sent.length = 0;
    useCleaStore.setState({ sessionId: "sess-cmd", sending: false });
    const chatPromise = useCleaStore.getState().sendMessage("Status?", undefined, {
      preserveView: true,
      source: "harness_commander",
    });
    await flushMicrotasks();
    const chatReq = sock.sent.find((r) => r.method === "chat.send");
    expect(chatReq?.params).toEqual({ text: "Status?", source: "harness_commander" });
    sock.respond(chatReq!.id, { ok: true, text: "All good", tool_calls: [] });
    await chatPromise;
  });

  it("prunes all per-run state, orphaned items, and command buffers on deleteRun, clearRuns, and harness.run_deleted", async () => {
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
    sock.sent.length = 0;

    useHarnessStore.setState({
      shellLoaded: true,
      runsById: {
        "run-a": makeRun({ run_id: "run-a", status: "succeeded", latest_seq: 10 }),
        "run-b": makeRun({ run_id: "run-b", status: "running", latest_seq: 20 }),
        "run-c": makeRun({ run_id: "run-c", status: "failed", latest_seq: 30 }),
      },
      runOrder: ["run-a", "run-b", "run-c"],
      focusedRunId: "run-a",
      activeRunId: "run-a",
      selectedItemId: "item-a1",
      itemsById: {
        "item-a1": makeItem({ item_id: "item-a1", seq: 1 }),
        "item-b1": makeItem({ item_id: "item-b1", seq: 2 }),
        "item-c1": makeItem({ item_id: "item-c1", seq: 3 }),
      },
      itemIdsByRun: {
        "run-a": ["item-a1"],
        "run-b": ["item-b1"],
        "run-c": ["item-c1"],
      },
      commandChunksByItem: {
        "cmd-a": {
          runId: "run-a",
          itemId: "cmd-a",
          chunks: [{ stream: "stdout", chunk: "out-a" }],
          totalBytes: 5,
          truncated: false,
        },
        "cmd-b": {
          runId: "run-b",
          itemId: "cmd-b",
          chunks: [{ stream: "stdout", chunk: "out-b" }],
          totalBytes: 5,
          truncated: false,
        },
      },
      latestCommandItemIdByRun: { "run-a": "cmd-a", "run-b": "cmd-b" },
      pendingApprovalsByRun: {
        "run-a": [
          {
            approvalId: "ap-a",
            runId: "run-a",
            itemId: "item-a1",
            tool: "manage_file",
            arguments: {},
            riskLevel: "reversible",
            timeoutSeconds: 60,
            status: "pending",
          },
        ],
      },
      lastSeqByRun: { "run-a": 10, "run-b": 20, "run-c": 30 },
      resyncAfterSeqByRun: { "run-a": 8, "run-b": 15 },
      tokenBudgetByRun: {
        "run-a": {
          input_tokens: 100,
          output_tokens: 20,
          cloud_tokens: 0,
          local_ceiling_tokens: 12288,
          local_context_window: 16384,
        },
      },
      artifactsByRun: { "run-a": { foo: "bar" } },
      checkpointsByRun: {
        "run-a": [
          {
            checkpoint_id: "ck-a",
            run_id: "run-a",
            turn_index: 1,
            from_ref: "abc123",
            to_ref: "def456",
            created_at: "2026-12-27T00:00:00Z",
          },
        ],
      },
      checkpointDiffByRun: { "run-a": null },
      checkpointDiffLoadingByRun: { "run-a": false },
      checkpointDiffLoadingIdByRun: { "run-a": null },
      checkpointDiffErrorByRun: { "run-a": null },
      checkpointRollbackPendingByRun: { "run-a": false },
      checkpointRollbackErrorByRun: { "run-a": null },
      hasOlderByRun: { "run-a": true },
      nextBeforeSeqByRun: { "run-a": 1 },
      historyStatusByRun: { "run-a": "idle" },
      historyErrorByRun: { "run-a": null },
      steerStatusByRun: { "run-a": { pending: false, lastMessage: "ok", error: null } },
      modeUpdatingByRun: { "run-a": false },
    });

    // Queue a command output chunk for run-a before deleting it to ensure queue pruning
    useHarnessStore.getState().applyHarnessEvent({
      frame_type: "event",
      event: "harness.command_output",
      data: { run_id: "run-a", item_id: "cmd-a", stream: "stdout", chunk: "stale-chunk" },
    });

    // 1. deleteRun returns false without pruning when backend reports deleted=false
    const missPromise = useHarnessStore.getState().deleteRun("run-missing");
    await flushMicrotasks();
    const missReq = sock.sent.find((r) => r.method === "harness.run_delete");
    expect(missReq?.params).toEqual({ run_id: "run-missing" });
    sock.respond(missReq!.id, { ok: true, run_id: "run-missing", deleted: false });
    expect(await missPromise).toBe(false);
    expect(useHarnessStore.getState().runOrder).toEqual(["run-a", "run-b", "run-c"]);

    // 2. deleteRun removes run-a and all dependent state cleanly
    sock.sent.length = 0;
    const delPromise = useHarnessStore.getState().deleteRun("run-a");
    await flushMicrotasks();
    const delReq = sock.sent.find((r) => r.method === "harness.run_delete");
    expect(delReq?.params).toEqual({ run_id: "run-a" });
    sock.respond(delReq!.id, { ok: true, run_id: "run-a", deleted: true });
    expect(await delPromise).toBe(true);

    // Flushing rAF queue after delete must not resurrect run-a command buffer
    flushCommandOutputQueue();

    const afterDel = useHarnessStore.getState();
    expect(afterDel.runOrder).toEqual(["run-b", "run-c"]);
    expect(afterDel.runsById["run-a"]).toBeUndefined();
    expect(afterDel.itemsById["item-a1"]).toBeUndefined();
    expect(afterDel.itemsById["item-b1"]).toBeDefined();
    expect(afterDel.commandChunksByItem["cmd-a"]).toBeUndefined();
    expect(afterDel.commandChunksByItem["cmd-b"]).toBeDefined();
    expect(afterDel.latestCommandItemIdByRun["run-a"]).toBeUndefined();
    expect(afterDel.pendingApprovalsByRun["run-a"]).toBeUndefined();
    expect(afterDel.lastSeqByRun["run-a"]).toBeUndefined();
    expect(afterDel.resyncAfterSeqByRun["run-a"]).toBeUndefined();
    expect(afterDel.tokenBudgetByRun["run-a"]).toBeUndefined();
    expect(afterDel.artifactsByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointsByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointDiffByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointDiffLoadingByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointDiffLoadingIdByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointDiffErrorByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointRollbackPendingByRun["run-a"]).toBeUndefined();
    expect(afterDel.checkpointRollbackErrorByRun["run-a"]).toBeUndefined();
    expect(afterDel.hasOlderByRun["run-a"]).toBeUndefined();
    expect(afterDel.nextBeforeSeqByRun["run-a"]).toBeUndefined();
    expect(afterDel.historyStatusByRun["run-a"]).toBeUndefined();
    expect(afterDel.historyErrorByRun["run-a"]).toBeUndefined();
    expect(afterDel.steerStatusByRun["run-a"]).toBeUndefined();
    expect(afterDel.modeUpdatingByRun["run-a"]).toBeUndefined();
    expect(afterDel.focusedRunId).toBeNull();
    expect(afterDel.activeRunId).toBeNull();
    expect(afterDel.selectedItemId).toBeNull();

    // 3. clearRuns(false) sends include_active=false and prunes deleted_ids
    sock.sent.length = 0;
    const clearPromise = useHarnessStore.getState().clearRuns(false);
    await flushMicrotasks();
    const clearReq = sock.sent.find((r) => r.method === "harness.runs_clear");
    expect(clearReq?.params).toEqual({ include_active: false });
    sock.respond(clearReq!.id, { ok: true, deleted_ids: ["run-c"], deleted_count: 1 });
    expect(await clearPromise).toBe(1);
    expect(useHarnessStore.getState().runOrder).toEqual(["run-b"]);
    expect(useHarnessStore.getState().itemsById["item-c1"]).toBeUndefined();

    // 4. harness.run_deleted event syncs removal without mutating useCleaStore
    const cleaSpy = vi.fn();
    const unsubClea = useCleaStore.subscribe(cleaSpy);
    useCleaStore.getState().applyEvent({
      frame_type: "event",
      event: "harness.run_deleted",
      data: { run_id: "run-b" },
    });
    expect(cleaSpy).not.toHaveBeenCalled();
    expect(useHarnessStore.getState().runOrder).toEqual([]);
    expect(useHarnessStore.getState().runsById["run-b"]).toBeUndefined();
    expect(useHarnessStore.getState().itemsById["item-b1"]).toBeUndefined();
    expect(useHarnessStore.getState().commandChunksByItem["cmd-b"]).toBeUndefined();
    unsubClea();
  });
});
