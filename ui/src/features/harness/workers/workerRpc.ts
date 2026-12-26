/**
 * Typed Web Worker RPC client with AbortSignal cancellation and key-based superseding.
 *
 * Modeled after the worker-rpc pattern: callers associate requests with an
 * optional superseding `key`; issuing a newer call with the same key aborts the
 * previous in-flight request cleanly so stale results never overwrite fresh UI.
 */

export interface WorkerRpcRequestEnvelope<TPayload = unknown> {
  type: "request";
  id: number;
  method: string;
  payload: TPayload;
}

export interface WorkerRpcCancelEnvelope {
  type: "cancel";
  id: number;
}

export type WorkerRpcOutboundEnvelope<TPayload = unknown> =
  WorkerRpcRequestEnvelope<TPayload> | WorkerRpcCancelEnvelope;

export interface WorkerRpcResponseEnvelope<TResult = unknown> {
  type: "response";
  id: number;
  ok: true;
  result: TResult;
}

export interface WorkerRpcErrorEnvelope {
  type: "response";
  id: number;
  ok: false;
  error: string;
  aborted?: boolean;
}

export type WorkerRpcInboundEnvelope<TResult = unknown> =
  WorkerRpcResponseEnvelope<TResult> | WorkerRpcErrorEnvelope;

export interface WorkerLike {
  postMessage: (message: unknown) => void;
  terminate: () => void;
  onmessage: ((event: MessageEvent<unknown>) => void) | null;
  onerror: ((event: ErrorEvent | { message?: string }) => void) | null;
}

export interface WorkerRpcCallOptions {
  /** Supersede any prior in-flight request sharing this key. */
  key?: string;
  /** External cancellation signal. */
  signal?: AbortSignal;
}

export type WorkerRpcFallbackHandler = (
  method: string,
  payload: unknown,
  signal: AbortSignal,
) => Promise<unknown> | unknown;

export function createAbortError(message = "Worker request aborted"): Error {
  if (typeof DOMException !== "undefined") {
    return new DOMException(message, "AbortError");
  }
  const err = new Error(message);
  err.name = "AbortError";
  return err;
}

export function isAbortError(err: unknown): boolean {
  return (
    (typeof DOMException !== "undefined" &&
      err instanceof DOMException &&
      err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

interface PendingEntry {
  id: number;
  key?: string;
  resolve: (value: unknown) => void;
  reject: (reason: unknown) => void;
  cleanup: () => void;
  abortController: AbortController;
}

export class WorkerRpcClient {
  private worker: WorkerLike | null = null;
  private readonly factory: (() => WorkerLike | null) | null;
  private readonly fallback: WorkerRpcFallbackHandler | null;
  private nextId = 1;
  private disposed = false;
  private readonly pendingById = new Map<number, PendingEntry>();
  private readonly activeIdByKey = new Map<string, number>();

  constructor(options: {
    createWorker?: () => WorkerLike | null;
    fallback?: WorkerRpcFallbackHandler;
  }) {
    this.factory = options.createWorker ?? null;
    this.fallback = options.fallback ?? null;
  }

  private ensureWorker(): WorkerLike | null {
    if (this.disposed) return null;
    if (this.worker) return this.worker;
    if (!this.factory) return null;
    let instance: WorkerLike | null;
    try {
      instance = this.factory();
    } catch {
      return null;
    }
    if (!instance) return null;
    instance.onmessage = (event: MessageEvent<unknown>) => {
      this.handleMessage(event.data);
    };
    instance.onerror = (event: ErrorEvent | { message?: string }) => {
      const msg = event?.message || "Worker execution error";
      if (this.worker === instance) {
        this.worker = null;
        try {
          instance.terminate();
        } catch {
          // Ignore terminate errors after crash.
        }
      }
      this.rejectAll(new Error(msg));
    };
    this.worker = instance;
    return instance;
  }

  private handleMessage(raw: unknown): void {
    if (!raw || typeof raw !== "object") return;
    const msg = raw as WorkerRpcInboundEnvelope;
    if (msg.type !== "response" || typeof msg.id !== "number") return;
    const entry = this.pendingById.get(msg.id);
    if (!entry) return;
    this.removePending(entry);
    if (msg.ok) {
      entry.resolve(msg.result);
    } else if (msg.aborted) {
      entry.reject(createAbortError(msg.error || "Worker request aborted"));
    } else {
      entry.reject(new Error(msg.error || "Worker request failed"));
    }
  }

  private removePending(entry: PendingEntry): void {
    this.pendingById.delete(entry.id);
    if (entry.key !== undefined && this.activeIdByKey.get(entry.key) === entry.id) {
      this.activeIdByKey.delete(entry.key);
    }
    entry.cleanup();
  }

  private cancelEntry(entry: PendingEntry, reason: string, notifyWorker: boolean): void {
    if (!this.pendingById.has(entry.id)) return;
    this.removePending(entry);
    entry.abortController.abort();
    if (notifyWorker && this.worker) {
      try {
        const cancelMsg: WorkerRpcCancelEnvelope = { type: "cancel", id: entry.id };
        this.worker.postMessage(cancelMsg);
      } catch {
        // Ignore postMessage failures during cancellation/teardown.
      }
    }
    entry.reject(createAbortError(reason));
  }

  private rejectAll(error: Error): void {
    const entries = Array.from(this.pendingById.values());
    for (const entry of entries) {
      this.removePending(entry);
      entry.abortController.abort();
      entry.reject(error);
    }
  }

  get pendingCount(): number {
    return this.pendingById.size;
  }

  call<TPayload, TResult>(
    method: string,
    payload: TPayload,
    options: WorkerRpcCallOptions = {},
  ): Promise<TResult> {
    if (this.disposed) {
      return Promise.reject(createAbortError("WorkerRpcClient is disposed"));
    }
    if (options.signal?.aborted) {
      return Promise.reject(createAbortError("Request already aborted"));
    }

    if (options.key !== undefined) {
      const priorId = this.activeIdByKey.get(options.key);
      if (priorId !== undefined) {
        const priorEntry = this.pendingById.get(priorId);
        if (priorEntry) {
          this.cancelEntry(
            priorEntry,
            `Superseded by newer request for key '${options.key}'`,
            true,
          );
        }
      }
    }

    const id = this.nextId++;
    const abortController = new AbortController();
    const worker = this.ensureWorker();

    return new Promise<TResult>((resolve, reject) => {
      const onExternalAbort = () => {
        this.cancelEntry(entry, "Request aborted via AbortSignal", Boolean(worker));
      };

      const entry: PendingEntry = {
        id,
        key: options.key,
        resolve: resolve as (value: unknown) => void,
        reject,
        abortController,
        cleanup: () => {
          if (options.signal) {
            options.signal.removeEventListener("abort", onExternalAbort);
          }
        },
      };

      this.pendingById.set(id, entry);
      if (options.key !== undefined) {
        this.activeIdByKey.set(options.key, id);
      }
      if (options.signal) {
        options.signal.addEventListener("abort", onExternalAbort, { once: true });
      }

      if (worker) {
        try {
          const envelope: WorkerRpcRequestEnvelope<TPayload> = {
            type: "request",
            id,
            method,
            payload,
          };
          worker.postMessage(envelope);
        } catch (err) {
          this.removePending(entry);
          reject(err instanceof Error ? err : new Error(String(err)));
        }
        return;
      }

      if (!this.fallback) {
        this.removePending(entry);
        reject(new Error("Web Worker unavailable and no fallback handler provided."));
        return;
      }

      Promise.resolve()
        .then(() => this.fallback!(method, payload, abortController.signal))
        .then(
          (result) => {
            if (!this.pendingById.has(id)) return;
            this.removePending(entry);
            resolve(result as TResult);
          },
          (err) => {
            if (!this.pendingById.has(id)) return;
            this.removePending(entry);
            reject(err);
          },
        );
    });
  }

  cancelKey(key: string): void {
    const activeId = this.activeIdByKey.get(key);
    if (activeId === undefined) return;
    const entry = this.pendingById.get(activeId);
    if (entry) {
      this.cancelEntry(entry, `Cancelled request for key '${key}'`, true);
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.rejectAll(createAbortError("WorkerRpcClient disposed"));
    if (this.worker) {
      try {
        this.worker.terminate();
      } catch {
        // Ignore terminate errors on shutdown.
      }
      this.worker = null;
    }
  }
}
