/**
 * Off-main-thread unified diff parser and syntax tokenizer.
 *
 * Activated automatically by `InspectorPanel` when a diff exceeds
 * `DIFF_WORKER_LINE_THRESHOLD` (500 lines). Also exports pure
 * `parseAndTokenizeDiff()` for synchronous fallback and deterministic unit tests.
 */

import {
  WorkerRpcClient,
  createAbortError,
  type WorkerLike,
  type WorkerRpcErrorEnvelope,
  type WorkerRpcOutboundEnvelope,
  type WorkerRpcResponseEnvelope,
} from "./workerRpc";

export const DIFF_WORKER_LINE_THRESHOLD = 500;

export type DiffLineKind = "header" | "hunk" | "add" | "del" | "context";
export type DiffTokenKind = "plain" | "keyword" | "string" | "comment" | "number";

export interface DiffToken {
  kind: DiffTokenKind;
  text: string;
}

export interface ParsedDiffLine {
  index: number;
  kind: DiffLineKind;
  oldLine: number | null;
  newLine: number | null;
  prefix: string;
  content: string;
  tokens: DiffToken[];
}

export interface ParsedDiffResult {
  lines: ParsedDiffLine[];
  additions: number;
  deletions: number;
  totalLines: number;
  tokenizedBy: "worker" | "inline";
}

export interface TokenizeDiffRequest {
  diffText: string;
}

const HUNK_HEADER_RE = /^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@/;
const TOKEN_PATTERN =
  /(\/\/[^\n]*|#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b\d+(?:\.\d+)?\b|\b(?:const|let|var|function|return|if|else|for|while|import|export|from|type|interface|class|def|async|await|try|except|finally|None|null|undefined|true|false|True|False)\b)/g;

export function tokenizeCodeLine(line: string): DiffToken[] {
  if (!line) return [];
  const tokens: DiffToken[] = [];
  let lastIndex = 0;
  TOKEN_PATTERN.lastIndex = 0;
  let match: RegExpExecArray | null = TOKEN_PATTERN.exec(line);
  while (match !== null) {
    if (match.index > lastIndex) {
      tokens.push({ kind: "plain", text: line.slice(lastIndex, match.index) });
    }
    const text = match[0];
    let kind: DiffTokenKind = "keyword";
    if (text.startsWith("//") || text.startsWith("#")) {
      kind = "comment";
    } else if (text.startsWith('"') || text.startsWith("'") || text.startsWith("`")) {
      kind = "string";
    } else if (/^\d/.test(text)) {
      kind = "number";
    }
    tokens.push({ kind, text });
    lastIndex = match.index + text.length;
    match = TOKEN_PATTERN.exec(line);
  }
  if (lastIndex < line.length) {
    tokens.push({ kind: "plain", text: line.slice(lastIndex) });
  }
  return tokens;
}

export function countDiffLines(diffText: string): number {
  if (!diffText) return 0;
  return diffText.replace(/\r\n/g, "\n").split("\n").length;
}

export function shouldUseDiffWorker(diffText: string): boolean {
  return countDiffLines(diffText) > DIFF_WORKER_LINE_THRESHOLD;
}

export function parseAndTokenizeDiff(
  diffText: string,
  options?: { signal?: AbortSignal; tokenizedBy?: "worker" | "inline" },
): ParsedDiffResult {
  const signal = options?.signal;
  const tokenizedBy = options?.tokenizedBy ?? "inline";
  if (!diffText) {
    return { lines: [], additions: 0, deletions: 0, totalLines: 0, tokenizedBy };
  }

  const rawLines = diffText.replace(/\r\n/g, "\n").split("\n");
  const lines: ParsedDiffLine[] = [];
  let oldLine = 0;
  let newLine = 0;
  let additions = 0;
  let deletions = 0;

  for (let i = 0; i < rawLines.length; i += 1) {
    if (signal && i % 256 === 0 && signal.aborted) {
      throw createAbortError("Diff tokenization cancelled");
    }
    const raw = rawLines[i];
    if (
      raw.startsWith("diff --git") ||
      raw.startsWith("index ") ||
      raw.startsWith("--- ") ||
      raw.startsWith("+++ ") ||
      raw.startsWith("new file mode") ||
      raw.startsWith("deleted file mode")
    ) {
      lines.push({
        index: i,
        kind: "header",
        oldLine: null,
        newLine: null,
        prefix: "",
        content: raw,
        tokens: [{ kind: "plain", text: raw }],
      });
      continue;
    }

    const hunkMatch = HUNK_HEADER_RE.exec(raw);
    if (hunkMatch) {
      oldLine = Number.parseInt(hunkMatch[1], 10);
      newLine = Number.parseInt(hunkMatch[2], 10);
      lines.push({
        index: i,
        kind: "hunk",
        oldLine: null,
        newLine: null,
        prefix: "",
        content: raw,
        tokens: [{ kind: "plain", text: raw }],
      });
      continue;
    }

    if (raw.startsWith("+")) {
      additions += 1;
      const content = raw.slice(1);
      lines.push({
        index: i,
        kind: "add",
        oldLine: null,
        newLine: newLine > 0 ? newLine++ : null,
        prefix: "+",
        content,
        tokens: tokenizeCodeLine(content),
      });
      continue;
    }

    if (raw.startsWith("-")) {
      deletions += 1;
      const content = raw.slice(1);
      lines.push({
        index: i,
        kind: "del",
        oldLine: oldLine > 0 ? oldLine++ : null,
        newLine: null,
        prefix: "-",
        content,
        tokens: tokenizeCodeLine(content),
      });
      continue;
    }

    if (raw.startsWith("\\ ")) {
      lines.push({
        index: i,
        kind: "header",
        oldLine: null,
        newLine: null,
        prefix: "",
        content: raw,
        tokens: [{ kind: "comment", text: raw }],
      });
      continue;
    }

    const prefix = raw.startsWith(" ") ? " " : "";
    const content = prefix ? raw.slice(1) : raw;
    lines.push({
      index: i,
      kind: "context",
      oldLine: oldLine > 0 ? oldLine++ : null,
      newLine: newLine > 0 ? newLine++ : null,
      prefix,
      content,
      tokens: tokenizeCodeLine(content),
    });
  }

  return {
    lines,
    additions,
    deletions,
    totalLines: rawLines.length,
    tokenizedBy,
  };
}

let sharedClient: WorkerRpcClient | null = null;

function createDiffWorkerInstance(): WorkerLike | null {
  if (typeof Worker === "undefined") return null;
  try {
    return new Worker(new URL("./diffWorker.ts", import.meta.url), {
      type: "module",
    }) as unknown as WorkerLike;
  } catch {
    return null;
  }
}

export function getDiffWorkerClient(): WorkerRpcClient {
  if (!sharedClient) {
    sharedClient = new WorkerRpcClient({
      createWorker: createDiffWorkerInstance,
      fallback: (_method, payload, signal) => {
        const req = payload as TokenizeDiffRequest;
        return parseAndTokenizeDiff(req.diffText, { signal, tokenizedBy: "worker" });
      },
    });
  }
  return sharedClient;
}

export function setDiffWorkerClientForTesting(client: WorkerRpcClient | null): void {
  sharedClient = client;
}

export function tokenizeDiffAsync(
  diffText: string,
  options: { key: string; signal?: AbortSignal },
): Promise<ParsedDiffResult> {
  return getDiffWorkerClient().call<TokenizeDiffRequest, ParsedDiffResult>(
    "tokenize_diff",
    { diffText },
    options,
  );
}

// Worker runtime entrypoint (executed only inside a dedicated Web Worker global scope).
const workerGlobal =
  typeof globalThis !== "undefined"
    ? (globalThis as {
        WorkerGlobalScope?: new (...args: never[]) => unknown;
        onmessage?:
          ((event: MessageEvent<WorkerRpcOutboundEnvelope<TokenizeDiffRequest>>) => void) | null;
        postMessage?: (message: unknown) => void;
      })
    : null;
const isDedicatedWorker = Boolean(
  workerGlobal &&
  typeof window === "undefined" &&
  typeof workerGlobal.WorkerGlobalScope === "function" &&
  typeof workerGlobal.postMessage === "function",
);

if (isDedicatedWorker && workerGlobal && workerGlobal.postMessage) {
  const postReply = workerGlobal.postMessage.bind(workerGlobal);
  const MAX_CANCELLED_IDS = 256;
  const cancelledIds = new Set<number>();
  const recordCancelledId = (id: number) => {
    cancelledIds.add(id);
    if (cancelledIds.size > MAX_CANCELLED_IDS) {
      const oldest = cancelledIds.values().next().value;
      if (oldest !== undefined) cancelledIds.delete(oldest);
    }
  };
  workerGlobal.onmessage = (
    event: MessageEvent<WorkerRpcOutboundEnvelope<TokenizeDiffRequest>>,
  ) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "cancel") {
      recordCancelledId(msg.id);
      return;
    }
    if (msg.type !== "request" || msg.method !== "tokenize_diff") {
      const errReply: WorkerRpcErrorEnvelope = {
        type: "response",
        id: msg.id,
        ok: false,
        error: `Unsupported worker method: ${String((msg as { method?: unknown }).method)}`,
      };
      postReply(errReply);
      return;
    }
    if (cancelledIds.has(msg.id)) {
      cancelledIds.delete(msg.id);
      const abortedReply: WorkerRpcErrorEnvelope = {
        type: "response",
        id: msg.id,
        ok: false,
        error: "Cancelled before start",
        aborted: true,
      };
      postReply(abortedReply);
      return;
    }

    try {
      const result = parseAndTokenizeDiff(msg.payload?.diffText ?? "", {
        tokenizedBy: "worker",
      });
      if (cancelledIds.has(msg.id)) {
        cancelledIds.delete(msg.id);
        const abortedReply: WorkerRpcErrorEnvelope = {
          type: "response",
          id: msg.id,
          ok: false,
          error: "Cancelled during tokenization",
          aborted: true,
        };
        postReply(abortedReply);
        return;
      }
      const reply: WorkerRpcResponseEnvelope<ParsedDiffResult> = {
        type: "response",
        id: msg.id,
        ok: true,
        result,
      };
      postReply(reply);
    } catch (err) {
      cancelledIds.delete(msg.id);
      const errReply: WorkerRpcErrorEnvelope = {
        type: "response",
        id: msg.id,
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      };
      postReply(errReply);
    }
  };
}
