import { describe, expect, it } from "vitest";
import {
  DIFF_WORKER_LINE_THRESHOLD,
  parseAndTokenizeDiff,
  shouldUseDiffWorker,
} from "./diffWorker";
import {
  WorkerRpcClient,
  isAbortError,
  type WorkerLike,
  type WorkerRpcOutboundEnvelope,
} from "./workerRpc";

class FakeWorker implements WorkerLike {
  onmessage: ((event: MessageEvent<unknown>) => void) | null = null;
  onerror: ((event: ErrorEvent | { message?: string }) => void) | null = null;
  sent: WorkerRpcOutboundEnvelope[] = [];
  terminated = false;

  postMessage(message: unknown): void {
    this.sent.push(message as WorkerRpcOutboundEnvelope);
  }

  terminate(): void {
    this.terminated = true;
  }

  emitResponse(data: unknown): void {
    this.onmessage?.({ data } as MessageEvent<unknown>);
  }
}

describe("WorkerRpcClient", () => {
  it("resolves correlated request/response messages", async () => {
    const worker = new FakeWorker();
    const client = new WorkerRpcClient({ createWorker: () => worker });

    const promise = client.call<{ x: number }, { y: number }>("double", { x: 21 });
    expect(worker.sent).toHaveLength(1);
    const req = worker.sent[0];
    expect(req.type).toBe("request");

    worker.emitResponse({ type: "response", id: req.id, ok: true, result: { y: 42 } });
    await expect(promise).resolves.toEqual({ y: 42 });
    expect(client.pendingCount).toBe(0);
    client.dispose();
  });

  it("supports AbortSignal cancellation and sends cancel envelope to worker", async () => {
    const worker = new FakeWorker();
    const client = new WorkerRpcClient({ createWorker: () => worker });
    const controller = new AbortController();

    const promise = client.call("tokenize_diff", { diffText: "a" }, { signal: controller.signal });
    const reqId = worker.sent[0].id;
    controller.abort();

    await expect(promise).rejects.toSatisfy(isAbortError);
    expect(worker.sent.some((m) => m.type === "cancel" && m.id === reqId)).toBe(true);
    expect(client.pendingCount).toBe(0);
    client.dispose();
  });

  it("supersedes prior in-flight request with the same key", async () => {
    const worker = new FakeWorker();
    const client = new WorkerRpcClient({ createWorker: () => worker });

    const first = client.call<string, string>("tokenize_diff", "old", { key: "diff:run-1:a" });
    const firstId = worker.sent[0].id;
    const second = client.call<string, string>("tokenize_diff", "new", { key: "diff:run-1:a" });
    const secondReq = worker.sent.find((m) => m.type === "request" && m.id !== firstId);
    expect(secondReq).toBeDefined();

    await expect(first).rejects.toSatisfy(isAbortError);
    expect(worker.sent.some((m) => m.type === "cancel" && m.id === firstId)).toBe(true);

    worker.emitResponse({ type: "response", id: secondReq!.id, ok: true, result: "fresh-result" });
    await expect(second).resolves.toBe("fresh-result");
    expect(client.pendingCount).toBe(0);
    client.dispose();
  });

  it("falls back cleanly when Worker is unavailable and terminates on dispose", async () => {
    const fallbackClient = new WorkerRpcClient({
      createWorker: () => null,
      fallback: (_method, payload) => ({ echoed: payload }),
    });
    await expect(fallbackClient.call("echo", "hi")).resolves.toEqual({ echoed: "hi" });
    fallbackClient.dispose();

    const worker = new FakeWorker();
    const managed = new WorkerRpcClient({ createWorker: () => worker });
    const inflight = managed.call("work", {});
    managed.dispose();
    await expect(inflight).rejects.toSatisfy(isAbortError);
    expect(worker.terminated).toBe(true);
  });

  it("terminates crashed worker on onerror and spawns a fresh worker for subsequent calls", async () => {
    const workers: FakeWorker[] = [];
    const client = new WorkerRpcClient({
      createWorker: () => {
        const w = new FakeWorker();
        workers.push(w);
        return w;
      },
    });

    const failing = client.call("tokenize_diff", { diffText: "bad" });
    workers[0].onerror?.({ message: "boom" });
    await expect(failing).rejects.toThrow("boom");
    expect(workers[0].terminated).toBe(true);

    const recovered = client.call("tokenize_diff", { diffText: "good" });
    expect(workers).toHaveLength(2);
    const req = workers[1].sent[0];
    workers[1].emitResponse({ type: "response", id: req.id, ok: true, result: "ok" });
    await expect(recovered).resolves.toBe("ok");
    client.dispose();
  });
});

describe("diffWorker parsing & routing threshold", () => {
  it("routes diffs strictly larger than 500 lines to the worker", () => {
    const atThreshold = Array.from({ length: DIFF_WORKER_LINE_THRESHOLD }, (_, i) => `+l${i}`).join(
      "\n",
    );
    const overThreshold = Array.from(
      { length: DIFF_WORKER_LINE_THRESHOLD + 1 },
      (_, i) => `+l${i}`,
    ).join("\n");
    expect(shouldUseDiffWorker(atThreshold)).toBe(false);
    expect(shouldUseDiffWorker(overThreshold)).toBe(true);
  });

  it("parses unified diff hunks, counts additions/deletions, and tokenizes syntax", () => {
    const diff = [
      "diff --git a/src/a.ts b/src/a.ts",
      "--- a/src/a.ts",
      "+++ b/src/a.ts",
      "@@ -1,2 +1,2 @@",
      '-const oldName = "before";',
      '+const newName = "after"; // updated',
    ].join("\n");
    const parsed = parseAndTokenizeDiff(diff, { tokenizedBy: "worker" });
    expect(parsed.tokenizedBy).toBe("worker");
    expect(parsed.additions).toBe(1);
    expect(parsed.deletions).toBe(1);
    const addLine = parsed.lines.find((l) => l.kind === "add");
    expect(addLine?.newLine).toBe(1);
    expect(addLine?.tokens.some((t) => t.kind === "keyword" && t.text === "const")).toBe(true);
    expect(addLine?.tokens.some((t) => t.kind === "string" && t.text === '"after"')).toBe(true);
    expect(addLine?.tokens.some((t) => t.kind === "comment")).toBe(true);
  });

  it("does not increment line numbers on no-newline diff markers", () => {
    const diff = ["@@ -1,2 +1,2 @@", "-old", "\\ No newline at end of file", "+new"].join("\n");
    const parsed = parseAndTokenizeDiff(diff);
    const marker = parsed.lines.find((l) => l.content.startsWith("\\ "));
    expect(marker?.kind).toBe("header");
    expect(marker?.oldLine).toBeNull();
    expect(marker?.newLine).toBeNull();
    const addLine = parsed.lines.find((l) => l.kind === "add");
    expect(addLine?.newLine).toBe(1);
  });
});
