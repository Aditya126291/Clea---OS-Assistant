import { create } from "zustand";
import type { CleaClient } from "./client";
import type {
  ApprovalDecision,
  CleaEvent,
  HarnessAdapterId,
  HarnessAdapterInfo,
  HarnessApprovalScope,
  HarnessAttachment,
  HarnessCheckpointDiffResult,
  HarnessCheckpointItem,
  HarnessCheckpointRollbackResult,
  HarnessCommandOutputData,
  HarnessCommandStream,
  HarnessInteractionMode,
  HarnessModelRoute,
  HarnessPermissionMode,
  HarnessProject,
  HarnessRunCreateParams,
  HarnessRunSnapshotResult,
  HarnessRunStatus,
  HarnessRunSteerParams,
  HarnessRunSummary,
  HarnessTimelineItem,
  HarnessTokenBudget,
  RiskTier,
} from "./types";

export type HarnessNavSection =
  "workspace" | "projects" | "agents" | "workflows" | "tools" | "settings";

export type HarnessGridFilter = "all" | "active" | "idle" | "completed" | "cancelled";

export const DEFAULT_SHELL_LIMIT = 50;
export const DEFAULT_RUN_SNAPSHOT_LIMIT = 80;
export const DEFAULT_HISTORY_PAGE_LIMIT = 50;
export const MAX_COMMAND_BUFFER_BYTES = 256 * 1024;
export const MAX_COMMAND_BUFFER_CHUNKS = 2048;

export type HarnessHistoryLoadState = "idle" | "loading" | "error";

export interface HarnessPendingApproval {
  approvalId: string;
  runId: string;
  itemId: string | null;
  tool: string;
  arguments: Record<string, unknown>;
  riskLevel: RiskTier;
  timeoutSeconds: number;
  reason?: string;
  createdAt?: string;
  seq?: number;
  status: "pending" | "submitting";
}

export interface HarnessCommandChunk {
  stream: HarnessCommandStream;
  chunk: string;
}

export interface HarnessCommandBuffer {
  runId: string;
  itemId: string;
  chunks: HarnessCommandChunk[];
  totalBytes: number;
  truncated: boolean;
}

export interface HarnessDraftConfig {
  goal: string;
  workspacePath: string;
  adapter: HarnessAdapterId;
  attachments: HarnessAttachment[];
  maxSteps: number;
  interactionMode: HarnessInteractionMode;
  permissionMode: HarnessPermissionMode;
  modelRoute: HarnessModelRoute;
  sourceChatSessionId: string | null;
}

export interface HarnessSteerState {
  pending: boolean;
  lastMessage: string | null;
  error: string | null;
}

export interface HarnessStoreState {
  runsById: Record<string, HarnessRunSummary>;
  runOrder: string[];
  projects: HarnessProject[];
  adapters: HarnessAdapterInfo[];
  projectsLoading: boolean;
  adaptersLoading: boolean;
  activeProjectPath: string | null;
  selectedNav: HarnessNavSection;
  gridFilter: HarnessGridFilter;
  focusedRunId: string | null;
  searchQuery: string;

  globalSeq: number;
  shellLoaded: boolean;
  shellLoading: boolean;
  shellError: string | null;

  activeRunId: string | null;
  selectedItemId: string | null;
  runSnapshotLoading: boolean;
  runSnapshotError: string | null;

  itemsById: Record<string, HarnessTimelineItem>;
  itemIdsByRun: Record<string, string[]>;
  pendingApprovalsByRun: Record<string, HarnessPendingApproval[]>;
  commandChunksByItem: Record<string, HarnessCommandBuffer>;
  latestCommandItemIdByRun: Record<string, string>;
  lastSeqByRun: Record<string, number>;
  resyncAfterSeqByRun: Record<string, number>;
  reconnectResyncCount: number;

  tokenBudgetByRun: Record<string, HarnessTokenBudget>;
  artifactsByRun: Record<string, Record<string, unknown>>;
  checkpointsByRun: Record<string, HarnessCheckpointItem[]>;
  checkpointDiffByRun: Record<string, HarnessCheckpointDiffResult | null>;
  checkpointDiffLoadingByRun: Record<string, boolean>;
  checkpointDiffLoadingIdByRun: Record<string, string | null>;
  checkpointDiffErrorByRun: Record<string, string | null>;
  checkpointRollbackPendingByRun: Record<string, boolean>;
  checkpointRollbackErrorByRun: Record<string, string | null>;
  hasOlderByRun: Record<string, boolean>;
  nextBeforeSeqByRun: Record<string, number | null>;
  historyStatusByRun: Record<string, HarnessHistoryLoadState>;
  historyErrorByRun: Record<string, string | null>;

  steerStatusByRun: Record<string, HarnessSteerState>;
  modeUpdatingByRun: Record<string, boolean>;
  creatingRun: boolean;
  actionError: string | null;

  draft: HarnessDraftConfig;
  draftAdapterExplicit: boolean;

  loadShellSnapshot: (limit?: number) => Promise<void>;
  loadProjects: () => Promise<void>;
  loadAdapters: () => Promise<void>;
  addProject: (path: string, name?: string) => Promise<HarnessProject | null>;
  removeProject: (projectId: string) => Promise<boolean>;
  setActiveProject: (path: string | null) => void;
  setSelectedNav: (nav: HarnessNavSection) => void;
  setGridFilter: (filter: HarnessGridFilter) => void;
  setFocusedRunId: (runId: string | null) => void;
  setSearchQuery: (query: string) => void;

  openRun: (runId: string, limit?: number) => Promise<void>;
  ensureRunSnapshot: (runId: string, limit?: number) => Promise<void>;
  loadOlderHistory: (runId: string, limit?: number) => Promise<void>;
  createRun: (params?: Partial<HarnessRunCreateParams>) => Promise<HarnessRunSummary | null>;
  steerRun: (
    runId: string,
    instruction: string,
    attachments?: HarnessAttachment[],
  ) => Promise<boolean>;
  cancelRun: (runId: string, reason?: string) => Promise<boolean>;
  deleteRun: (runId: string) => Promise<boolean>;
  clearRuns: (includeActive?: boolean) => Promise<number>;
  setRunMode: (
    runId: string,
    patch: {
      interaction_mode?: HarnessInteractionMode;
      permission_mode?: HarnessPermissionMode;
      model_route?: HarnessModelRoute;
    },
  ) => Promise<boolean>;
  approveRun: (
    runId: string,
    approvalId: string,
    decision: ApprovalDecision,
    scope?: HarnessApprovalScope,
  ) => Promise<boolean>;
  loadCheckpointDiff: (
    runId: string,
    checkpointId?: string,
    maxLines?: number,
  ) => Promise<HarnessCheckpointDiffResult | null>;
  rollbackCheckpoint: (
    runId: string,
    checkpointId: string,
    confirm: boolean,
    expectedCurrentRef?: string,
  ) => Promise<HarnessCheckpointRollbackResult | null>;

  startNewRunDraft: (prefill?: {
    goal?: string;
    workspacePath?: string;
    adapter?: HarnessAdapterId;
    sourceChatSessionId?: string | null;
  }) => void;
  setDraft: (patch: Partial<HarnessDraftConfig>) => void;
  selectItem: (itemId: string | null) => void;
  clearCommandOutput: (itemId: string) => void;
  clearActionError: () => void;

  applyHarnessEvent: (event: CleaEvent) => void;
  handleReconnect: () => Promise<void>;
  reset: () => void;
}

const EMPTY_STRING_ARRAY: string[] = [];
const EMPTY_APPROVALS: HarnessPendingApproval[] = [];
const EMPTY_CHECKPOINTS: HarnessCheckpointItem[] = [];
const EMPTY_ATTACHMENTS: HarnessAttachment[] = [];

const DEFAULT_DRAFT: HarnessDraftConfig = {
  goal: "",
  workspacePath: "",
  adapter: "clea_local",
  attachments: EMPTY_ATTACHMENTS,
  maxSteps: 35,
  interactionMode: "execute",
  permissionMode: "supervised",
  modelRoute: "auto",
  sourceChatSessionId: null,
};

let boundClient: CleaClient | null = null;
let openRunEpoch = 0;
let checkpointDiffEpoch = 0;
const checkpointDiffEpochByRun: Record<string, number> = {};
let shellLoadEpoch = 0;
let snapshotGeneration = 0;
let historyEpochByRun: Record<string, number> = {};
let pendingShellLoadOnConnect = false;
const inflightSnapshotRuns = new Set<string>();
const hydratedSnapshotRuns = new Set<string>();

function bumpHistoryEpoch(runId: string): number {
  const next = (historyEpochByRun[runId] ?? 0) + 1;
  historyEpochByRun[runId] = next;
  return next;
}

export function resolveDefaultHarnessAdapter(adapters: HarnessAdapterInfo[]): HarnessAdapterId {
  return adapters.some((a) => a.adapter === "antigravity" && a.available)
    ? "antigravity"
    : "clea_local";
}

function mergeRunSummaryPreferNewer(
  prevRun: HarnessRunSummary | undefined,
  incoming: HarnessRunSummary,
): HarnessRunSummary {
  if (!prevRun) return incoming;
  const prevSeq = prevRun.latest_seq ?? 0;
  const incSeq = incoming.latest_seq ?? 0;
  if (prevSeq > incSeq) {
    // Keep newer live status/progress/tokens while backfilling metadata from snapshot
    return {
      ...incoming,
      adapter: prevRun.adapter ?? incoming.adapter,
      active_model: prevRun.active_model ?? incoming.active_model,
      effort: prevRun.effort ?? incoming.effort,
      goal_mode: prevRun.goal_mode ?? incoming.goal_mode,
      cli_session_id: prevRun.cli_session_id ?? incoming.cli_session_id,
      attachments: prevRun.attachments ?? incoming.attachments,
      status: prevRun.status ?? incoming.status,
      interaction_mode: prevRun.interaction_mode ?? incoming.interaction_mode,
      permission_mode: prevRun.permission_mode ?? incoming.permission_mode,
      model_route: prevRun.model_route ?? incoming.model_route,
      provider_route: prevRun.provider_route ?? incoming.provider_route,
      steps_taken: Math.max(prevRun.steps_taken ?? 0, incoming.steps_taken ?? 0),
      max_steps: prevRun.max_steps ?? incoming.max_steps,
      goal_verified:
        prevRun.goal_verified !== undefined && prevRun.goal_verified !== null
          ? prevRun.goal_verified
          : incoming.goal_verified,
      verification_scope: prevRun.verification_scope ?? incoming.verification_scope,
      input_tokens: Math.max(prevRun.input_tokens ?? 0, incoming.input_tokens ?? 0),
      output_tokens: Math.max(prevRun.output_tokens ?? 0, incoming.output_tokens ?? 0),
      cloud_tokens: Math.max(prevRun.cloud_tokens ?? 0, incoming.cloud_tokens ?? 0),
      last_hop_input_tokens: prevRun.last_hop_input_tokens ?? incoming.last_hop_input_tokens ?? 0,
      last_hop_output_tokens:
        prevRun.last_hop_output_tokens ?? incoming.last_hop_output_tokens ?? 0,
      latest_seq: prevSeq,
      summary: prevRun.summary || incoming.summary,
      error: prevRun.error !== undefined && prevRun.error !== null ? prevRun.error : incoming.error,
      updated_at: prevRun.updated_at || incoming.updated_at,
      finished_at: prevRun.finished_at ?? incoming.finished_at,
    };
  }
  return incoming;
}

interface QueuedCommandOutput {
  runId: string;
  itemId: string;
  stream: HarnessCommandStream;
  chunk: string;
  truncated: boolean;
}

let pendingCommandQueue: QueuedCommandOutput[] = [];
let pendingRafId: number | null = null;
let pendingFallbackTimer: ReturnType<typeof setTimeout> | null = null;

export function setHarnessClient(client: CleaClient | null): void {
  boundClient = client;
}

export function getHarnessClient(): CleaClient | null {
  return boundClient;
}

export function isTerminalHarnessStatus(
  status: HarnessRunStatus | string | null | undefined,
): boolean {
  return status === "succeeded" || status === "failed" || status === "cancelled";
}

export function isExternalCliAdapter(
  adapter: HarnessAdapterId | string | null | undefined,
): boolean {
  return Boolean(adapter && adapter !== "clea_local");
}

export function canSteerHarnessRun(run: HarnessRunSummary | null | undefined): boolean {
  if (!run) return false;
  if (isExternalCliAdapter(run.adapter)) return true;
  return !isTerminalHarnessStatus(run.status);
}

function isRiskTier(value: unknown): value is RiskTier {
  return value === "read_only" || value === "reversible" || value === "destructive";
}

function utf8ByteLength(text: string): number {
  if (typeof TextEncoder !== "undefined") {
    return new TextEncoder().encode(text).length;
  }
  return text.length;
}

function normalizePendingApproval(
  runId: string,
  raw: Record<string, unknown>,
): HarnessPendingApproval | null {
  const approvalId = typeof raw.approval_id === "string" ? raw.approval_id : "";
  const tool = typeof raw.tool === "string" ? raw.tool : "";
  if (!approvalId || !tool) return null;
  const rawArgs = raw.arguments;
  const args =
    rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)
      ? (rawArgs as Record<string, unknown>)
      : {};
  return {
    approvalId,
    runId,
    itemId: typeof raw.item_id === "string" ? raw.item_id : null,
    tool,
    arguments: args,
    riskLevel: isRiskTier(raw.risk_level) ? raw.risk_level : "reversible",
    timeoutSeconds: typeof raw.timeout_seconds === "number" ? raw.timeout_seconds : 120,
    reason: typeof raw.reason === "string" ? raw.reason : undefined,
    createdAt: typeof raw.created_at === "string" ? raw.created_at : undefined,
    status: "pending",
  };
}

function sortItemIdsBySeq(ids: string[], itemsById: Record<string, HarnessTimelineItem>): string[] {
  const seen = new Set<string>();
  const unique: string[] = [];
  for (const id of ids) {
    if (!seen.has(id) && itemsById[id]) {
      seen.add(id);
      unique.push(id);
    }
  }
  unique.sort((a, b) => {
    const seqA = itemsById[a]?.seq ?? Number.MAX_SAFE_INTEGER;
    const seqB = itemsById[b]?.seq ?? Number.MAX_SAFE_INTEGER;
    if (seqA !== seqB) return seqA - seqB;
    return a.localeCompare(b);
  });
  return unique;
}

function insertItemIdInOrder(
  existing: string[],
  itemId: string,
  itemSeq: number | undefined,
  itemsById: Record<string, HarnessTimelineItem>,
): string[] {
  if (existing.includes(itemId)) {
    return existing;
  }
  const targetSeq = itemSeq ?? Number.MAX_SAFE_INTEGER;
  if (existing.length === 0) {
    return [itemId];
  }
  const lastId = existing[existing.length - 1];
  const lastSeq = itemsById[lastId]?.seq ?? Number.MAX_SAFE_INTEGER;
  if (targetSeq >= lastSeq) {
    return [...existing, itemId];
  }
  const next = [...existing];
  let insertIdx = next.length;
  for (let i = 0; i < next.length; i += 1) {
    const curSeq = itemsById[next[i]]?.seq ?? Number.MAX_SAFE_INTEGER;
    if (targetSeq < curSeq) {
      insertIdx = i;
      break;
    }
  }
  next.splice(insertIdx, 0, itemId);
  return next;
}

function appendToCommandBuffer(
  existing: HarnessCommandBuffer | undefined,
  entry: QueuedCommandOutput,
): HarnessCommandBuffer {
  const chunks: HarnessCommandChunk[] = existing
    ? [...existing.chunks, { stream: entry.stream, chunk: entry.chunk }]
    : [{ stream: entry.stream, chunk: entry.chunk }];
  let totalBytes = (existing?.totalBytes ?? 0) + utf8ByteLength(entry.chunk);
  let truncated = Boolean(existing?.truncated || entry.truncated);

  while (chunks.length > MAX_COMMAND_BUFFER_CHUNKS) {
    const removed = chunks.shift();
    if (removed) {
      totalBytes = Math.max(0, totalBytes - utf8ByteLength(removed.chunk));
    }
    truncated = true;
  }

  while (totalBytes > MAX_COMMAND_BUFFER_BYTES && chunks.length > 1) {
    const removed = chunks.shift();
    if (removed) {
      totalBytes = Math.max(0, totalBytes - utf8ByteLength(removed.chunk));
    }
    truncated = true;
  }

  // If a single remaining chunk itself exceeds MAX_COMMAND_BUFFER_BYTES, keep its tail.
  if (totalBytes > MAX_COMMAND_BUFFER_BYTES && chunks.length === 1) {
    const only = chunks[0];
    const sliced = only.chunk.slice(-MAX_COMMAND_BUFFER_BYTES);
    chunks[0] = { stream: only.stream, chunk: sliced };
    totalBytes = utf8ByteLength(sliced);
    truncated = true;
  }

  return {
    runId: entry.runId,
    itemId: entry.itemId,
    chunks,
    totalBytes,
    truncated,
  };
}

function cancelScheduledCommandFlush(): void {
  if (pendingRafId !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(pendingRafId);
  }
  pendingRafId = null;
  if (pendingFallbackTimer !== null) {
    clearTimeout(pendingFallbackTimer);
    pendingFallbackTimer = null;
  }
}

export function flushCommandOutputQueue(): void {
  cancelScheduledCommandFlush();
  if (pendingCommandQueue.length === 0) return;
  const batch = pendingCommandQueue;
  pendingCommandQueue = [];

  useHarnessStore.setState((state) => {
    const nextBuffers = { ...state.commandChunksByItem };
    let nextLatest = state.latestCommandItemIdByRun;
    let latestChanged = false;
    for (const entry of batch) {
      nextBuffers[entry.itemId] = appendToCommandBuffer(nextBuffers[entry.itemId], entry);
      if (nextLatest[entry.runId] !== entry.itemId) {
        if (!latestChanged) {
          nextLatest = { ...nextLatest };
          latestChanged = true;
        }
        nextLatest[entry.runId] = entry.itemId;
      }
    }
    return latestChanged
      ? { commandChunksByItem: nextBuffers, latestCommandItemIdByRun: nextLatest }
      : { commandChunksByItem: nextBuffers };
  });
}

function scheduleCommandOutputFlush(): void {
  if (pendingRafId !== null || pendingFallbackTimer !== null) {
    return;
  }
  if (typeof requestAnimationFrame === "function") {
    pendingRafId = requestAnimationFrame(() => {
      pendingRafId = null;
      flushCommandOutputQueue();
    });
  } else {
    pendingFallbackTimer = setTimeout(() => {
      pendingFallbackTimer = null;
      flushCommandOutputQueue();
    }, 16);
  }
}

function mergeRunSnapshotIntoState(
  state: HarnessStoreState,
  runId: string,
  res: HarnessRunSnapshotResult,
): Partial<HarnessStoreState> {
  const items = res.items ?? [];
  const pendingRaw = res.pending_approvals ?? [];
  const snapshotPendingApprovals = pendingRaw
    .map((entry) => normalizePendingApproval(runId, entry as Record<string, unknown>))
    .filter((entry): entry is HarnessPendingApproval => entry !== null);

  const nextItemsById = { ...state.itemsById };
  const resSnapshotSeq = res.snapshot_seq ?? 0;
  const snapshotIdSet = new Set<string>();
  const snapshotIds: string[] = [];
  for (const item of items) {
    const existing = state.itemsById[item.item_id];
    if (existing && (existing.seq ?? 0) > (item.seq ?? 0)) {
      nextItemsById[item.item_id] = existing;
    } else {
      nextItemsById[item.item_id] = item;
    }
    snapshotIdSet.add(item.item_id);
    snapshotIds.push(item.item_id);
  }
  // Preserve live in-flight items with seq > snapshot_seq or active streaming deltas at snapshot_seq
  for (const existingId of state.itemIdsByRun[runId] ?? EMPTY_STRING_ARRAY) {
    if (snapshotIdSet.has(existingId)) continue;
    const existing = state.itemsById[existingId];
    const isNewer = existing && (existing.seq ?? 0) > resSnapshotSeq;
    const isActiveDeltaStream =
      existing &&
      (existing.status === "running" || existing.status === "streaming") &&
      (existing.seq ?? 0) >= resSnapshotSeq;
    if (isNewer || isActiveDeltaStream) {
      nextItemsById[existingId] = existing;
      snapshotIds.push(existingId);
    }
  }
  const orderedIds = sortItemIdsBySeq(snapshotIds, nextItemsById);
  const mergedRun = mergeRunSummaryPreferNewer(state.runsById[runId], res.run);
  const mergedIsTerminal = isTerminalHarnessStatus(mergedRun.status);

  // Merge pending approvals: preserve submitting state and any live approvals newer than snapshot_seq
  const existingApprovals = state.pendingApprovalsByRun[runId] ?? EMPTY_APPROVALS;
  let mergedApprovals: HarnessPendingApproval[];
  if (mergedIsTerminal) {
    mergedApprovals = EMPTY_APPROVALS;
  } else {
    const existingById = new Map(existingApprovals.map((a) => [a.approvalId, a]));
    const byId = new Map<string, HarnessPendingApproval>();
    for (const snapAppr of snapshotPendingApprovals) {
      const prevAppr = existingById.get(snapAppr.approvalId);
      byId.set(
        snapAppr.approvalId,
        prevAppr?.status === "submitting" ? { ...snapAppr, status: "submitting" } : snapAppr,
      );
    }
    for (const prevAppr of existingApprovals) {
      if (!byId.has(prevAppr.approvalId) && (prevAppr.seq ?? 0) > resSnapshotSeq) {
        byId.set(prevAppr.approvalId, prevAppr);
      }
    }
    mergedApprovals = Array.from(byId.values());
  }

  const snapshotSeq = Math.max(
    state.lastSeqByRun[runId] ?? 0,
    resSnapshotSeq,
    mergedRun.latest_seq ?? 0,
  );
  const nextRunOrder = state.runOrder.includes(runId) ? state.runOrder : [runId, ...state.runOrder];

  return {
    runsById: { ...state.runsById, [runId]: mergedRun },
    runOrder: nextRunOrder,
    itemsById: nextItemsById,
    itemIdsByRun: { ...state.itemIdsByRun, [runId]: orderedIds },
    pendingApprovalsByRun: { ...state.pendingApprovalsByRun, [runId]: mergedApprovals },
    lastSeqByRun: { ...state.lastSeqByRun, [runId]: snapshotSeq },
    tokenBudgetByRun: res.token_budget
      ? { ...state.tokenBudgetByRun, [runId]: res.token_budget }
      : state.tokenBudgetByRun,
    artifactsByRun: {
      ...state.artifactsByRun,
      [runId]: (res.artifacts as Record<string, unknown> | undefined) ?? {},
    },
    checkpointsByRun: {
      ...state.checkpointsByRun,
      [runId]: res.checkpoints ?? EMPTY_CHECKPOINTS,
    },
    hasOlderByRun: { ...state.hasOlderByRun, [runId]: Boolean(res.has_older) },
    nextBeforeSeqByRun: {
      ...state.nextBeforeSeqByRun,
      [runId]: res.next_before_seq ?? null,
    },
    historyStatusByRun: { ...state.historyStatusByRun, [runId]: "idle" },
    historyErrorByRun: { ...state.historyErrorByRun, [runId]: null },
  };
}

function omitKeys<T>(record: Record<string, T>, keys: Set<string>): Record<string, T> {
  let changed = false;
  const next: Record<string, T> = {};
  for (const [k, v] of Object.entries(record)) {
    if (keys.has(k)) {
      changed = true;
    } else {
      next[k] = v;
    }
  }
  return changed ? next : record;
}

function pruneRunsFromState(
  state: HarnessStoreState,
  deletedIds: string[],
): Partial<HarnessStoreState> {
  const uniqueIds = new Set(deletedIds.filter((id) => Boolean(id)));
  if (uniqueIds.size === 0) return state;

  const deletedItemIds = new Set<string>();
  for (const id of uniqueIds) {
    hydratedSnapshotRuns.delete(id);
    inflightSnapshotRuns.delete(id);
    delete historyEpochByRun[id];
    delete checkpointDiffEpochByRun[id];
    for (const itemId of state.itemIdsByRun[id] ?? EMPTY_STRING_ARRAY) {
      deletedItemIds.add(itemId);
    }
  }

  pendingCommandQueue = pendingCommandQueue.filter(
    (entry) => !uniqueIds.has(entry.runId) && !deletedItemIds.has(entry.itemId),
  );

  const deletedChunkIds = new Set<string>();
  for (const [itemId, buf] of Object.entries(state.commandChunksByItem)) {
    if (uniqueIds.has(buf.runId) || deletedItemIds.has(itemId)) {
      deletedChunkIds.add(itemId);
    }
  }

  const nextRunOrder = state.runOrder.filter((id) => !uniqueIds.has(id));
  const focusedDeleted = Boolean(state.focusedRunId && uniqueIds.has(state.focusedRunId));
  const activeDeleted = Boolean(state.activeRunId && uniqueIds.has(state.activeRunId));
  const selectedItemDeleted = Boolean(
    state.selectedItemId && deletedItemIds.has(state.selectedItemId),
  );

  return {
    runsById: omitKeys(state.runsById, uniqueIds),
    runOrder: nextRunOrder.length === state.runOrder.length ? state.runOrder : nextRunOrder,
    itemIdsByRun: omitKeys(state.itemIdsByRun, uniqueIds),
    itemsById:
      deletedItemIds.size > 0 ? omitKeys(state.itemsById, deletedItemIds) : state.itemsById,
    commandChunksByItem:
      deletedChunkIds.size > 0
        ? omitKeys(state.commandChunksByItem, deletedChunkIds)
        : state.commandChunksByItem,
    pendingApprovalsByRun: omitKeys(state.pendingApprovalsByRun, uniqueIds),
    lastSeqByRun: omitKeys(state.lastSeqByRun, uniqueIds),
    resyncAfterSeqByRun: omitKeys(state.resyncAfterSeqByRun, uniqueIds),
    tokenBudgetByRun: omitKeys(state.tokenBudgetByRun, uniqueIds),
    artifactsByRun: omitKeys(state.artifactsByRun, uniqueIds),
    checkpointsByRun: omitKeys(state.checkpointsByRun, uniqueIds),
    checkpointDiffByRun: omitKeys(state.checkpointDiffByRun, uniqueIds),
    checkpointDiffLoadingByRun: omitKeys(state.checkpointDiffLoadingByRun, uniqueIds),
    checkpointDiffLoadingIdByRun: omitKeys(state.checkpointDiffLoadingIdByRun, uniqueIds),
    checkpointDiffErrorByRun: omitKeys(state.checkpointDiffErrorByRun, uniqueIds),
    checkpointRollbackPendingByRun: omitKeys(state.checkpointRollbackPendingByRun, uniqueIds),
    checkpointRollbackErrorByRun: omitKeys(state.checkpointRollbackErrorByRun, uniqueIds),
    hasOlderByRun: omitKeys(state.hasOlderByRun, uniqueIds),
    nextBeforeSeqByRun: omitKeys(state.nextBeforeSeqByRun, uniqueIds),
    historyStatusByRun: omitKeys(state.historyStatusByRun, uniqueIds),
    historyErrorByRun: omitKeys(state.historyErrorByRun, uniqueIds),
    steerStatusByRun: omitKeys(state.steerStatusByRun, uniqueIds),
    modeUpdatingByRun: omitKeys(state.modeUpdatingByRun, uniqueIds),
    latestCommandItemIdByRun: omitKeys(state.latestCommandItemIdByRun, uniqueIds),
    focusedRunId: focusedDeleted ? null : state.focusedRunId,
    activeRunId: activeDeleted ? null : state.activeRunId,
    selectedItemId: activeDeleted || selectedItemDeleted ? null : state.selectedItemId,
  };
}

function makeInitialState() {
  return {
    runsById: {} as Record<string, HarnessRunSummary>,
    runOrder: [] as string[],
    projects: [] as HarnessProject[],
    adapters: [] as HarnessAdapterInfo[],
    projectsLoading: false,
    adaptersLoading: false,
    activeProjectPath: null as string | null,
    selectedNav: "workspace" as HarnessNavSection,
    gridFilter: "all" as HarnessGridFilter,
    focusedRunId: null as string | null,
    searchQuery: "",

    globalSeq: 0,
    shellLoaded: false,
    shellLoading: false,
    shellError: null as string | null,

    activeRunId: null as string | null,
    selectedItemId: null as string | null,
    runSnapshotLoading: false,
    runSnapshotError: null as string | null,

    itemsById: {} as Record<string, HarnessTimelineItem>,
    itemIdsByRun: {} as Record<string, string[]>,
    pendingApprovalsByRun: {} as Record<string, HarnessPendingApproval[]>,
    commandChunksByItem: {} as Record<string, HarnessCommandBuffer>,
    latestCommandItemIdByRun: {} as Record<string, string>,
    lastSeqByRun: {} as Record<string, number>,
    resyncAfterSeqByRun: {} as Record<string, number>,
    reconnectResyncCount: 0,

    tokenBudgetByRun: {} as Record<string, HarnessTokenBudget>,
    artifactsByRun: {} as Record<string, Record<string, unknown>>,
    checkpointsByRun: {} as Record<string, HarnessCheckpointItem[]>,
    checkpointDiffByRun: {} as Record<string, HarnessCheckpointDiffResult | null>,
    checkpointDiffLoadingByRun: {} as Record<string, boolean>,
    checkpointDiffLoadingIdByRun: {} as Record<string, string | null>,
    checkpointDiffErrorByRun: {} as Record<string, string | null>,
    checkpointRollbackPendingByRun: {} as Record<string, boolean>,
    checkpointRollbackErrorByRun: {} as Record<string, string | null>,
    hasOlderByRun: {} as Record<string, boolean>,
    nextBeforeSeqByRun: {} as Record<string, number | null>,
    historyStatusByRun: {} as Record<string, HarnessHistoryLoadState>,
    historyErrorByRun: {} as Record<string, string | null>,

    steerStatusByRun: {} as Record<string, HarnessSteerState>,
    modeUpdatingByRun: {} as Record<string, boolean>,
    creatingRun: false,
    actionError: null as string | null,

    draft: { ...DEFAULT_DRAFT },
    draftAdapterExplicit: false,
  };
}

export const useHarnessStore = create<HarnessStoreState>((set, get) => ({
  ...makeInitialState(),

  loadShellSnapshot: async (limit = DEFAULT_SHELL_LIMIT) => {
    const client = boundClient;
    if (!client?.isConnected) {
      pendingShellLoadOnConnect = true;
      return;
    }
    const epoch = ++shellLoadEpoch;
    pendingShellLoadOnConnect = false;
    set({ shellLoading: true, shellError: null });
    try {
      const res = await client.request("harness.shell_snapshot", { limit });
      if (epoch !== shellLoadEpoch) return;
      const runs = res.runs ?? [];
      set((state) => {
        const nextRunsById = { ...state.runsById };
        const nextLastSeq = { ...state.lastSeqByRun };
        const nextOrder: string[] = [];
        for (const run of runs) {
          const merged = mergeRunSummaryPreferNewer(state.runsById[run.run_id], run);
          nextRunsById[run.run_id] = merged;
          nextOrder.push(run.run_id);
          const seq = merged.latest_seq ?? 0;
          if (seq > (nextLastSeq[run.run_id] ?? 0)) {
            nextLastSeq[run.run_id] = seq;
          }
        }
        const nextProjects = res.projects !== undefined ? res.projects : state.projects;
        const nextAdapters = res.adapters !== undefined ? res.adapters : state.adapters;
        let nextActiveProjectPath = state.activeProjectPath;
        if (!state.shellLoaded && nextActiveProjectPath === null && nextProjects.length > 0) {
          nextActiveProjectPath = nextProjects[0].path;
        }
        const nextDraftBase =
          nextActiveProjectPath && !state.draft.workspacePath.trim()
            ? { ...state.draft, workspacePath: nextActiveProjectPath }
            : state.draft;
        const nextDraft =
          !state.draftAdapterExplicit && nextAdapters.length > 0
            ? { ...nextDraftBase, adapter: resolveDefaultHarnessAdapter(nextAdapters) }
            : nextDraftBase;
        return {
          runsById: nextRunsById,
          runOrder: nextOrder,
          projects: nextProjects,
          adapters: nextAdapters,
          activeProjectPath: nextActiveProjectPath,
          draft: nextDraft,
          globalSeq: res.global_seq ?? state.globalSeq,
          lastSeqByRun: nextLastSeq,
          shellLoaded: true,
          shellLoading: false,
          shellError: null,
        };
      });
    } catch (err) {
      if (epoch !== shellLoadEpoch) return;
      set({
        shellLoading: false,
        shellError: err instanceof Error ? err.message : String(err),
      });
    }
  },

  loadProjects: async () => {
    const client = boundClient;
    if (!client?.isConnected) return;
    set({ projectsLoading: true });
    try {
      const res = await client.request("harness.projects_list", {});
      const projects = res.projects ?? [];
      set((state) => ({
        projects,
        projectsLoading: false,
        activeProjectPath: state.activeProjectPath ?? projects[0]?.path ?? null,
      }));
    } catch (err) {
      set({
        projectsLoading: false,
        actionError: err instanceof Error ? err.message : String(err),
      });
    }
  },

  loadAdapters: async () => {
    const client = boundClient;
    if (!client?.isConnected) return;
    set({ adaptersLoading: true });
    try {
      const res = await client.request("harness.adapters_list", {});
      const nextAdapters = res.adapters ?? [];
      set((state) => ({
        adapters: nextAdapters,
        adaptersLoading: false,
        draft:
          !state.draftAdapterExplicit && nextAdapters.length > 0
            ? { ...state.draft, adapter: resolveDefaultHarnessAdapter(nextAdapters) }
            : state.draft,
      }));
    } catch (err) {
      set({
        adaptersLoading: false,
        actionError: err instanceof Error ? err.message : String(err),
      });
    }
  },

  addProject: async (rawPath, rawName) => {
    const client = boundClient;
    const path = rawPath.trim();
    if (!path) return null;
    if (!client?.isConnected) {
      set({ actionError: "Not connected to Clea daemon." });
      return null;
    }
    set({ actionError: null });
    try {
      const trimmedName = rawName?.trim();
      const res = await client.request("harness.project_add", {
        path,
        ...(trimmedName ? { name: trimmedName } : {}),
      });
      const project = res.project;
      set((state) => {
        const rest = state.projects.filter(
          (p) => p.project_id !== project.project_id && p.path !== project.path,
        );
        return {
          projects: [project, ...rest],
          activeProjectPath: project.path,
          draft: { ...state.draft, workspacePath: project.path },
        };
      });
      return project;
    } catch (err) {
      set({ actionError: err instanceof Error ? err.message : String(err) });
      return null;
    }
  },

  removeProject: async (projectId) => {
    const client = boundClient;
    if (!client?.isConnected) {
      set({ actionError: "Not connected to Clea daemon." });
      return false;
    }
    set({ actionError: null });
    try {
      const res = await client.request("harness.project_remove", { project_id: projectId });
      if (res.removed) {
        set((state) => {
          const removed = state.projects.find((p) => p.project_id === projectId);
          const nextProjects = state.projects.filter((p) => p.project_id !== projectId);
          const wasActive = removed && state.activeProjectPath === removed.path;
          const nextActive = wasActive ? (nextProjects[0]?.path ?? null) : state.activeProjectPath;
          return {
            projects: nextProjects,
            activeProjectPath: nextActive,
            draft: wasActive ? { ...state.draft, workspacePath: nextActive ?? "" } : state.draft,
          };
        });
      }
      return Boolean(res.removed);
    } catch (err) {
      set({ actionError: err instanceof Error ? err.message : String(err) });
      return false;
    }
  },

  setActiveProject: (path) => {
    set((state) => ({
      activeProjectPath: path,
      draft: { ...state.draft, workspacePath: path ?? "" },
    }));
  },

  setSelectedNav: (nav) => set({ selectedNav: nav }),

  setGridFilter: (filter) => set({ gridFilter: filter }),

  setFocusedRunId: (runId) => {
    set((state) => ({
      focusedRunId: runId,
      activeRunId: runId ?? state.activeRunId,
    }));
    if (runId) {
      void get().ensureRunSnapshot(runId);
    }
  },

  setSearchQuery: (query) => set({ searchQuery: query }),

  openRun: async (runId, limit = DEFAULT_RUN_SNAPSHOT_LIMIT) => {
    const epoch = ++openRunEpoch;
    const gen = snapshotGeneration;
    bumpHistoryEpoch(runId);
    set((prev) => ({
      activeRunId: runId,
      selectedItemId: prev.activeRunId === runId ? prev.selectedItemId : null,
      runSnapshotLoading: true,
      runSnapshotError: null,
    }));
    const client = boundClient;
    if (!client?.isConnected) {
      set({ runSnapshotLoading: false });
      return;
    }

    try {
      const res = await client.request("harness.run_snapshot", { run_id: runId, limit });
      if (epoch !== openRunEpoch || gen !== snapshotGeneration) return;
      hydratedSnapshotRuns.add(runId);
      set((state) => ({
        ...mergeRunSnapshotIntoState(state, runId, res),
        runSnapshotLoading: false,
        runSnapshotError: null,
      }));
    } catch (err) {
      if (epoch !== openRunEpoch || gen !== snapshotGeneration) return;
      set({
        runSnapshotLoading: false,
        runSnapshotError: err instanceof Error ? err.message : String(err),
      });
    }
  },

  ensureRunSnapshot: async (runId, limit = DEFAULT_RUN_SNAPSHOT_LIMIT) => {
    const client = boundClient;
    if (!client?.isConnected) return;
    if (hydratedSnapshotRuns.has(runId) || inflightSnapshotRuns.has(runId)) return;
    const gen = snapshotGeneration;
    inflightSnapshotRuns.add(runId);
    try {
      const res = await client.request("harness.run_snapshot", { run_id: runId, limit });
      if (gen !== snapshotGeneration) return;
      hydratedSnapshotRuns.add(runId);
      set((state) => mergeRunSnapshotIntoState(state, runId, res));
    } catch {
      // Non-fatal background card hydration error; user can still click Inspect or focus.
    } finally {
      inflightSnapshotRuns.delete(runId);
    }
  },

  loadOlderHistory: async (runId, limit = DEFAULT_HISTORY_PAGE_LIMIT) => {
    const client = boundClient;
    const state = get();
    if (!client?.isConnected) return;
    if (state.historyStatusByRun[runId] === "loading") return;
    const hasOlder = state.hasOlderByRun[runId];
    const beforeSeq = state.nextBeforeSeqByRun[runId];
    if (!hasOlder || beforeSeq === null || beforeSeq === undefined) return;

    const pageEpoch = bumpHistoryEpoch(runId);

    set((prev) => ({
      historyStatusByRun: { ...prev.historyStatusByRun, [runId]: "loading" },
      historyErrorByRun: { ...prev.historyErrorByRun, [runId]: null },
    }));

    try {
      const res = await client.request("harness.run_history_page", {
        run_id: runId,
        before_seq: beforeSeq,
        limit,
      });
      if (historyEpochByRun[runId] !== pageEpoch) return;
      const olderItems = res.items ?? [];
      set((prev) => {
        const nextItemsById = { ...prev.itemsById };
        const existingIds = prev.itemIdsByRun[runId] ?? [];
        const existingIdSet = new Set(existingIds);
        const prependedIds: string[] = [];
        const seenOlder = new Set<string>();
        for (const item of olderItems) {
          const existing = prev.itemsById[item.item_id];
          if (existing && (existing.seq ?? 0) > (item.seq ?? 0)) {
            nextItemsById[item.item_id] = existing;
          } else {
            nextItemsById[item.item_id] = item;
          }
          // Keep backend first_seq page ordering: items returned by before_seq precede existing window items.
          if (!existingIdSet.has(item.item_id) && !seenOlder.has(item.item_id)) {
            seenOlder.add(item.item_id);
            prependedIds.push(item.item_id);
          }
        }
        const mergedIds = [...prependedIds, ...existingIds];
        return {
          itemsById: nextItemsById,
          itemIdsByRun: { ...prev.itemIdsByRun, [runId]: mergedIds },
          hasOlderByRun: { ...prev.hasOlderByRun, [runId]: Boolean(res.has_older) },
          nextBeforeSeqByRun: {
            ...prev.nextBeforeSeqByRun,
            [runId]: res.next_before_seq ?? null,
          },
          historyStatusByRun: { ...prev.historyStatusByRun, [runId]: "idle" },
          historyErrorByRun: { ...prev.historyErrorByRun, [runId]: null },
        };
      });
    } catch (err) {
      if (historyEpochByRun[runId] !== pageEpoch) return;
      set((prev) => ({
        historyStatusByRun: { ...prev.historyStatusByRun, [runId]: "error" },
        historyErrorByRun: {
          ...prev.historyErrorByRun,
          [runId]: err instanceof Error ? err.message : String(err),
        },
      }));
    }
  },

  createRun: async (overrideParams) => {
    const client = boundClient;
    if (!client?.isConnected) {
      set({ actionError: "Not connected to Clea daemon." });
      return null;
    }
    const draft = get().draft;
    const goal = (overrideParams?.goal ?? draft.goal).trim();
    if (!goal) return null;

    const workspaceRaw =
      overrideParams?.workspace_path !== undefined
        ? overrideParams.workspace_path
        : draft.workspacePath.trim() || get().activeProjectPath || null;

    const resolvedAdapter = overrideParams?.adapter ?? draft.adapter;
    const resolvedAttachments = overrideParams?.attachments ?? draft.attachments;
    const resolvedMaxSteps =
      overrideParams?.max_steps !== undefined
        ? overrideParams.max_steps
        : isExternalCliAdapter(resolvedAdapter)
          ? undefined
          : draft.maxSteps;

    const payload: HarnessRunCreateParams = {
      goal,
      title: overrideParams?.title,
      workspace_path: workspaceRaw,
      adapter: resolvedAdapter,
      ...(resolvedAttachments && resolvedAttachments.length > 0
        ? { attachments: resolvedAttachments }
        : {}),
      interaction_mode: overrideParams?.interaction_mode ?? draft.interactionMode,
      permission_mode: overrideParams?.permission_mode ?? draft.permissionMode,
      model_route: overrideParams?.model_route ?? draft.modelRoute,
      source_chat_session_id:
        overrideParams?.source_chat_session_id !== undefined
          ? overrideParams.source_chat_session_id
          : draft.sourceChatSessionId,
      ...(resolvedMaxSteps !== undefined ? { max_steps: resolvedMaxSteps } : {}),
      ...(overrideParams?.ssh_host ? { ssh_host: overrideParams.ssh_host } : {}),
      ...(overrideParams?.remote_path ? { remote_path: overrideParams.remote_path } : {}),
      run_id: overrideParams?.run_id,
    };

    set({ creatingRun: true, actionError: null });
    try {
      const res = await client.request("harness.run_create", payload);
      const run = res.run;
      set((state) => {
        const nextOrder = [run.run_id, ...state.runOrder.filter((id) => id !== run.run_id)];
        return {
          runsById: { ...state.runsById, [run.run_id]: run },
          runOrder: nextOrder,
          activeRunId: run.run_id,
          selectedItemId: null,
          lastSeqByRun: {
            ...state.lastSeqByRun,
            [run.run_id]: Math.max(state.lastSeqByRun[run.run_id] ?? 0, run.latest_seq ?? 0),
          },
          shellLoaded: true,
          creatingRun: false,
          draft: {
            ...state.draft,
            goal: "",
            attachments: EMPTY_ATTACHMENTS,
            sourceChatSessionId: null,
          },
        };
      });
      void get().openRun(run.run_id);
      return run;
    } catch (err) {
      set({
        creatingRun: false,
        actionError: err instanceof Error ? err.message : String(err),
      });
      return null;
    }
  },

  steerRun: async (runId, rawInstruction, attachments) => {
    const client = boundClient;
    const instruction = rawInstruction.trim();
    if (!client?.isConnected || !instruction) return false;
    const run = get().runsById[runId];
    if (run && !canSteerHarnessRun(run)) return false;

    set((state) => ({
      steerStatusByRun: {
        ...state.steerStatusByRun,
        [runId]: { pending: true, lastMessage: null, error: null },
      },
      actionError: null,
    }));

    try {
      const params: HarnessRunSteerParams =
        attachments && attachments.length > 0
          ? { run_id: runId, instruction, attachments }
          : { run_id: runId, instruction };
      const res = await client.request("harness.run_steer", params);
      const accepted = Boolean(res.accepted);
      set((state) => ({
        steerStatusByRun: {
          ...state.steerStatusByRun,
          [runId]: {
            pending: false,
            lastMessage: res.message || (accepted ? "Steering instruction queued." : null),
            error: accepted ? null : res.message || "Steering instruction was not accepted.",
          },
        },
      }));
      return accepted;
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      set((state) => ({
        steerStatusByRun: {
          ...state.steerStatusByRun,
          [runId]: { pending: false, lastMessage: null, error: message },
        },
        actionError: message,
      }));
      return false;
    }
  },

  cancelRun: async (runId, reason = "user_cancelled") => {
    const client = boundClient;
    if (!client?.isConnected) return false;
    set({ actionError: null });
    try {
      const res = await client.request("harness.run_cancel", {
        run_id: runId,
        reason,
      });
      return Boolean(res.cancelled);
    } catch (err) {
      set({ actionError: err instanceof Error ? err.message : String(err) });
      return false;
    }
  },

  deleteRun: async (runId) => {
    const client = boundClient;
    if (!client?.isConnected) return false;
    set({ actionError: null });
    try {
      const res = await client.request("harness.run_delete", { run_id: runId });
      if (res.deleted) {
        set((state) => pruneRunsFromState(state, [runId]));
        return true;
      }
      return false;
    } catch (err) {
      set({ actionError: err instanceof Error ? err.message : String(err) });
      return false;
    }
  },

  clearRuns: async (includeActive = false) => {
    const client = boundClient;
    if (!client?.isConnected) return 0;
    set({ actionError: null });
    try {
      const res = await client.request("harness.runs_clear", {
        include_active: Boolean(includeActive),
      });
      const deletedIds = res.deleted_ids ?? [];
      if (deletedIds.length > 0) {
        set((state) => pruneRunsFromState(state, deletedIds));
      }
      return res.deleted_count ?? 0;
    } catch (err) {
      set({ actionError: err instanceof Error ? err.message : String(err) });
      return 0;
    }
  },

  setRunMode: async (runId, patch) => {
    const client = boundClient;
    if (!client?.isConnected) return false;
    const existing = get().runsById[runId];
    if (!existing || isTerminalHarnessStatus(existing.status)) {
      return false;
    }

    set((state) => ({
      modeUpdatingByRun: { ...state.modeUpdatingByRun, [runId]: true },
      actionError: null,
    }));

    try {
      const res = await client.request("harness.run_set_mode", {
        run_id: runId,
        ...patch,
      });
      set((state) => ({
        runsById: { ...state.runsById, [runId]: res.run },
        modeUpdatingByRun: { ...state.modeUpdatingByRun, [runId]: false },
      }));
      return true;
    } catch (err) {
      set((state) => ({
        modeUpdatingByRun: { ...state.modeUpdatingByRun, [runId]: false },
        actionError: err instanceof Error ? err.message : String(err),
      }));
      return false;
    }
  },

  approveRun: async (runId, approvalId, decision, scope = "once") => {
    const client = boundClient;
    if (!client?.isConnected) return false;
    set((state) => ({
      actionError: null,
      pendingApprovalsByRun: {
        ...state.pendingApprovalsByRun,
        [runId]: (state.pendingApprovalsByRun[runId] ?? []).map((item) =>
          item.approvalId === approvalId ? { ...item, status: "submitting" as const } : item,
        ),
      },
    }));

    try {
      const res = await client.request("harness.run_approve", {
        run_id: runId,
        approval_id: approvalId,
        decision,
        scope,
      });
      if (res.resolved) {
        set((state) => ({
          pendingApprovalsByRun: {
            ...state.pendingApprovalsByRun,
            [runId]: (state.pendingApprovalsByRun[runId] ?? []).filter(
              (item) => item.approvalId !== approvalId,
            ),
          },
        }));
      } else {
        set((state) => ({
          actionError: "Approval could not be resolved; it may have expired or already closed.",
          pendingApprovalsByRun: {
            ...state.pendingApprovalsByRun,
            [runId]: (state.pendingApprovalsByRun[runId] ?? []).map((item) =>
              item.approvalId === approvalId ? { ...item, status: "pending" as const } : item,
            ),
          },
        }));
      }
      return Boolean(res.resolved);
    } catch (err) {
      set((state) => ({
        actionError: err instanceof Error ? err.message : String(err),
        pendingApprovalsByRun: {
          ...state.pendingApprovalsByRun,
          [runId]: (state.pendingApprovalsByRun[runId] ?? []).map((item) =>
            item.approvalId === approvalId ? { ...item, status: "pending" as const } : item,
          ),
        },
      }));
      return false;
    }
  },

  loadCheckpointDiff: async (runId, checkpointId, maxLines = 4000) => {
    const client = boundClient;
    if (!client?.isConnected) return null;
    const reqEpoch = ++checkpointDiffEpoch;
    checkpointDiffEpochByRun[runId] = reqEpoch;
    set((state) => ({
      checkpointDiffLoadingByRun: { ...state.checkpointDiffLoadingByRun, [runId]: true },
      checkpointDiffLoadingIdByRun: {
        ...state.checkpointDiffLoadingIdByRun,
        [runId]: checkpointId ?? null,
      },
      checkpointDiffErrorByRun: { ...state.checkpointDiffErrorByRun, [runId]: null },
    }));
    try {
      const res = await client.request("harness.checkpoint_diff", {
        run_id: runId,
        checkpoint_id: checkpointId ?? null,
        max_lines: maxLines,
      });
      if (checkpointDiffEpochByRun[runId] !== reqEpoch) {
        return null;
      }
      set((state) => ({
        checkpointDiffByRun: { ...state.checkpointDiffByRun, [runId]: res },
        checkpointDiffLoadingByRun: { ...state.checkpointDiffLoadingByRun, [runId]: false },
        checkpointDiffLoadingIdByRun: { ...state.checkpointDiffLoadingIdByRun, [runId]: null },
        checkpointDiffErrorByRun: { ...state.checkpointDiffErrorByRun, [runId]: null },
      }));
      return res;
    } catch (err) {
      if (checkpointDiffEpochByRun[runId] !== reqEpoch) {
        return null;
      }
      set((state) => ({
        checkpointDiffLoadingByRun: { ...state.checkpointDiffLoadingByRun, [runId]: false },
        checkpointDiffLoadingIdByRun: { ...state.checkpointDiffLoadingIdByRun, [runId]: null },
        checkpointDiffErrorByRun: {
          ...state.checkpointDiffErrorByRun,
          [runId]: err instanceof Error ? err.message : String(err),
        },
      }));
      return null;
    }
  },

  rollbackCheckpoint: async (runId, checkpointId, confirm, expectedCurrentRef) => {
    const client = boundClient;
    if (!client?.isConnected) return null;
    set((state) => ({
      checkpointRollbackPendingByRun: {
        ...state.checkpointRollbackPendingByRun,
        [runId]: true,
      },
      checkpointRollbackErrorByRun: { ...state.checkpointRollbackErrorByRun, [runId]: null },
    }));
    try {
      const res = await client.request("harness.checkpoint_rollback", {
        run_id: runId,
        checkpoint_id: checkpointId,
        confirm,
        expected_current_ref: expectedCurrentRef ?? null,
      });
      set((state) => ({
        checkpointRollbackPendingByRun: {
          ...state.checkpointRollbackPendingByRun,
          [runId]: false,
        },
        checkpointRollbackErrorByRun: {
          ...state.checkpointRollbackErrorByRun,
          [runId]: res.ok ? null : res.error || res.message || "Rollback failed.",
        },
        checkpointDiffByRun:
          res.ok && res.rolled_back
            ? { ...state.checkpointDiffByRun, [runId]: null }
            : state.checkpointDiffByRun,
      }));
      return res;
    } catch (err) {
      set((state) => ({
        checkpointRollbackPendingByRun: {
          ...state.checkpointRollbackPendingByRun,
          [runId]: false,
        },
        checkpointRollbackErrorByRun: {
          ...state.checkpointRollbackErrorByRun,
          [runId]: err instanceof Error ? err.message : String(err),
        },
      }));
      return null;
    }
  },

  startNewRunDraft: (prefill) => {
    openRunEpoch += 1;
    set((state) => ({
      activeRunId: null,
      selectedItemId: null,
      runSnapshotLoading: false,
      runSnapshotError: null,
      actionError: null,
      draftAdapterExplicit: prefill?.adapter !== undefined ? true : state.draftAdapterExplicit,
      draft: {
        ...state.draft,
        goal: prefill?.goal !== undefined ? prefill.goal : state.draft.goal,
        workspacePath:
          prefill?.workspacePath !== undefined ? prefill.workspacePath : state.draft.workspacePath,
        adapter: prefill?.adapter !== undefined ? prefill.adapter : state.draft.adapter,
        sourceChatSessionId:
          prefill?.sourceChatSessionId !== undefined
            ? prefill.sourceChatSessionId
            : state.draft.sourceChatSessionId,
      },
    }));
  },

  setDraft: (patch) => {
    set((state) => ({
      draft: { ...state.draft, ...patch },
      draftAdapterExplicit: patch.adapter !== undefined ? true : state.draftAdapterExplicit,
    }));
  },

  selectItem: (itemId) => set({ selectedItemId: itemId }),

  clearCommandOutput: (itemId) => {
    pendingCommandQueue = pendingCommandQueue.filter((q) => q.itemId !== itemId);
    set((state) => {
      const existing = state.commandChunksByItem[itemId];
      if (!existing) return state;
      const next = { ...state.commandChunksByItem };
      delete next[itemId];
      if (state.latestCommandItemIdByRun[existing.runId] === itemId) {
        const nextLatest = { ...state.latestCommandItemIdByRun };
        const fallback = Object.values(next).find((buf) => buf.runId === existing.runId);
        if (fallback) {
          nextLatest[existing.runId] = fallback.itemId;
        } else {
          delete nextLatest[existing.runId];
        }
        return { commandChunksByItem: next, latestCommandItemIdByRun: nextLatest };
      }
      return { commandChunksByItem: next };
    });
  },

  clearActionError: () => set({ actionError: null }),

  applyHarnessEvent: (event) => {
    switch (event.event) {
      case "harness.run_updated": {
        const d = event.data;
        const runId = d.run_id;
        set((state) => {
          const prevRun = state.runsById[runId];
          const nextStatus = d.status ?? prevRun?.status ?? "running";
          const nextIsTerminal = isTerminalHarnessStatus(nextStatus);
          const updatedRun: HarnessRunSummary = {
            run_id: runId,
            title: prevRun?.title || d.summary || runId,
            status: nextStatus,
            adapter: d.adapter ?? prevRun?.adapter ?? "clea_local",
            active_model:
              d.active_model !== undefined ? d.active_model : (prevRun?.active_model ?? null),
            effort: d.effort !== undefined ? d.effort : (prevRun?.effort ?? null),
            goal_mode: d.goal_mode ?? prevRun?.goal_mode ?? "auto",
            cli_session_id:
              d.cli_session_id !== undefined ? d.cli_session_id : (prevRun?.cli_session_id ?? null),
            attachments: prevRun?.attachments ?? EMPTY_ATTACHMENTS,
            interaction_mode: d.interaction_mode ?? prevRun?.interaction_mode ?? "execute",
            permission_mode: d.permission_mode ?? prevRun?.permission_mode ?? "supervised",
            model_route: d.model_route ?? prevRun?.model_route ?? "auto",
            provider_route: d.provider_route ?? prevRun?.provider_route ?? "local",
            workspace_path: prevRun?.workspace_path ?? null,
            branch_name: prevRun?.branch_name ?? null,
            source_chat_session_id: prevRun?.source_chat_session_id ?? null,
            goal: prevRun?.goal ?? "",
            steps_taken: d.steps_taken ?? prevRun?.steps_taken ?? 0,
            max_steps: d.max_steps ?? prevRun?.max_steps ?? 35,
            goal_verified:
              d.goal_verified !== undefined ? d.goal_verified : (prevRun?.goal_verified ?? null),
            verification_scope:
              d.verification_scope ?? prevRun?.verification_scope ?? "dispatch_only",
            input_tokens: d.token_budget?.input_tokens ?? prevRun?.input_tokens ?? 0,
            output_tokens: d.token_budget?.output_tokens ?? prevRun?.output_tokens ?? 0,
            cloud_tokens: d.token_budget?.cloud_tokens ?? prevRun?.cloud_tokens ?? 0,
            last_hop_input_tokens:
              d.token_budget?.last_hop_input_tokens ?? prevRun?.last_hop_input_tokens ?? 0,
            last_hop_output_tokens:
              d.token_budget?.last_hop_output_tokens ?? prevRun?.last_hop_output_tokens ?? 0,
            latest_seq: Math.max(prevRun?.latest_seq ?? 0, d.seq ?? 0),
            summary: d.summary ?? prevRun?.summary ?? "",
            error: d.error !== undefined ? d.error : (prevRun?.error ?? null),
            created_at: prevRun?.created_at ?? d.updated_at ?? "",
            updated_at: d.updated_at ?? prevRun?.updated_at ?? "",
            finished_at: prevRun?.finished_at ?? (nextIsTerminal ? (d.updated_at ?? null) : null),
          };

          const nextSeq = Math.max(state.lastSeqByRun[runId] ?? 0, d.seq ?? 0);
          const nextOrder = state.runOrder.includes(runId)
            ? state.runOrder
            : [runId, ...state.runOrder];
          const shouldClearApprovals =
            nextIsTerminal && (state.pendingApprovalsByRun[runId]?.length ?? 0) > 0;

          return {
            runsById: { ...state.runsById, [runId]: updatedRun },
            runOrder: nextOrder,
            lastSeqByRun:
              nextSeq !== state.lastSeqByRun[runId]
                ? { ...state.lastSeqByRun, [runId]: nextSeq }
                : state.lastSeqByRun,
            tokenBudgetByRun: d.token_budget
              ? { ...state.tokenBudgetByRun, [runId]: d.token_budget }
              : state.tokenBudgetByRun,
            pendingApprovalsByRun: shouldClearApprovals
              ? { ...state.pendingApprovalsByRun, [runId]: EMPTY_APPROVALS }
              : state.pendingApprovalsByRun,
          };
        });
        break;
      }

      case "harness.run_deleted": {
        const runId = event.data.run_id;
        if (runId) {
          set((state) => pruneRunsFromState(state, [runId]));
        }
        break;
      }

      case "harness.item_delta": {
        const d = event.data;
        const runId = d.run_id;
        const itemId = d.item_id;
        const field = d.field ?? "text";
        const delta = d.delta ?? "";
        set((state) => {
          const prevItem = state.itemsById[itemId];
          const incomingSeq = d.seq ?? 0;
          const prevSeq = state.lastSeqByRun[runId] ?? 0;
          if (!delta) {
            if (incomingSeq <= prevSeq) {
              return state;
            }
            return {
              lastSeqByRun: { ...state.lastSeqByRun, [runId]: incomingSeq },
            };
          }
          const baseItem: HarnessTimelineItem = prevItem ?? {
            item_id: itemId,
            kind: field === "plan" ? "plan" : "reasoning",
            seq: incomingSeq,
            status: "running",
            title: "",
            text: "",
          };
          const nextItem: HarnessTimelineItem =
            field === "title"
              ? { ...baseItem, title: `${baseItem.title ?? ""}${delta}` }
              : { ...baseItem, text: `${baseItem.text ?? ""}${delta}` };

          const nextItemsById = { ...state.itemsById, [itemId]: nextItem };
          const prevIds = state.itemIdsByRun[runId] ?? EMPTY_STRING_ARRAY;
          const nextIds = insertItemIdInOrder(prevIds, itemId, nextItem.seq, nextItemsById);
          const nextSeq = Math.max(prevSeq, incomingSeq);

          const partial: Partial<HarnessStoreState> = {
            itemsById: nextItemsById,
          };
          if (nextIds !== prevIds) {
            partial.itemIdsByRun = { ...state.itemIdsByRun, [runId]: nextIds };
          }
          if (nextSeq !== prevSeq) {
            partial.lastSeqByRun = { ...state.lastSeqByRun, [runId]: nextSeq };
          }
          return partial;
        });
        break;
      }

      case "harness.item_updated": {
        const d = event.data;
        const runId = d.run_id;
        const item = d.item;
        set((state) => {
          const nextItemsById = { ...state.itemsById, [item.item_id]: item };
          const prevIds = state.itemIdsByRun[runId] ?? EMPTY_STRING_ARRAY;
          const nextIds = insertItemIdInOrder(
            prevIds,
            item.item_id,
            item.seq ?? d.seq,
            nextItemsById,
          );
          const nextSeq = Math.max(state.lastSeqByRun[runId] ?? 0, d.seq ?? 0, item.seq ?? 0);

          let nextArtifactsByRun = state.artifactsByRun;
          if (
            item.tool === "ui_snapshot" &&
            item.status === "completed" &&
            item.result &&
            typeof item.result === "object"
          ) {
            const rawRes = item.result as Record<string, unknown>;
            const elems = Array.isArray(rawRes.elements) ? rawRes.elements : [];
            nextArtifactsByRun = {
              ...state.artifactsByRun,
              [runId]: {
                ...(state.artifactsByRun[runId] ?? {}),
                latest_ui_snapshot: {
                  window_title: rawRes.window_title,
                  transport: rawRes.transport,
                  element_count: elems.length,
                  elements: elems,
                  captured_at: item.updated_at || new Date().toISOString(),
                },
              },
            };
          }

          const partial: Partial<HarnessStoreState> = {
            itemsById: nextItemsById,
          };
          if (nextIds !== prevIds) {
            partial.itemIdsByRun = { ...state.itemIdsByRun, [runId]: nextIds };
          }
          if (nextSeq !== state.lastSeqByRun[runId]) {
            partial.lastSeqByRun = { ...state.lastSeqByRun, [runId]: nextSeq };
          }
          if (nextArtifactsByRun !== state.artifactsByRun) {
            partial.artifactsByRun = nextArtifactsByRun;
          }
          return partial;
        });
        break;
      }

      case "harness.command_output": {
        const d: HarnessCommandOutputData = event.data;
        pendingCommandQueue.push({
          runId: d.run_id,
          itemId: d.item_id,
          stream: d.stream ?? "stdout",
          chunk: d.chunk ?? "",
          truncated: Boolean(d.truncated),
        });
        scheduleCommandOutputFlush();
        break;
      }

      case "harness.approval_requested": {
        const d = event.data;
        const runId = d.run_id;
        set((state) => {
          const current = state.pendingApprovalsByRun[runId] ?? EMPTY_APPROVALS;
          const entry: HarnessPendingApproval = {
            approvalId: d.approval_id,
            runId,
            itemId: d.item_id ?? null,
            tool: d.tool,
            arguments: (d.arguments as Record<string, unknown> | undefined) ?? {},
            riskLevel: d.risk_level ?? "reversible",
            timeoutSeconds: d.timeout_seconds ?? 120,
            reason: d.reason ?? undefined,
            seq: d.seq,
            status: "pending",
          };
          const existsIdx = current.findIndex((a) => a.approvalId === d.approval_id);
          const nextApprovals =
            existsIdx >= 0
              ? current.map((a, idx) => (idx === existsIdx ? entry : a))
              : [...current, entry];
          const nextSeq = Math.max(state.lastSeqByRun[runId] ?? 0, d.seq ?? 0);
          const prevRun = state.runsById[runId];
          return {
            pendingApprovalsByRun: { ...state.pendingApprovalsByRun, [runId]: nextApprovals },
            lastSeqByRun: { ...state.lastSeqByRun, [runId]: nextSeq },
            runsById: prevRun
              ? { ...state.runsById, [runId]: { ...prevRun, status: "awaiting_approval" } }
              : state.runsById,
          };
        });
        break;
      }

      case "harness.approval_resolved": {
        const d = event.data;
        const runId = d.run_id;
        set((state) => {
          const current = state.pendingApprovalsByRun[runId] ?? EMPTY_APPROVALS;
          const nextApprovals = current.filter((a) => a.approvalId !== d.approval_id);
          const nextSeq = Math.max(state.lastSeqByRun[runId] ?? 0, d.seq ?? 0);
          return {
            pendingApprovalsByRun: { ...state.pendingApprovalsByRun, [runId]: nextApprovals },
            lastSeqByRun: { ...state.lastSeqByRun, [runId]: nextSeq },
          };
        });
        break;
      }

      case "harness.checkpoint_captured": {
        const d = event.data;
        const runId = d.run_id;
        const ckpt = d.checkpoint;
        set((state) => {
          const current = state.checkpointsByRun[runId] ?? EMPTY_CHECKPOINTS;
          const deduped = current.filter((c) => c.checkpoint_id !== ckpt.checkpoint_id);
          const nextCheckpoints = [ckpt, ...deduped].sort((a, b) => {
            const turnDiff = (b.turn_index ?? 0) - (a.turn_index ?? 0);
            if (turnDiff !== 0) return turnDiff;
            return (b.created_at ?? "").localeCompare(a.created_at ?? "");
          });
          const nextSeq = Math.max(state.lastSeqByRun[runId] ?? 0, d.seq ?? 0);
          return {
            checkpointsByRun: { ...state.checkpointsByRun, [runId]: nextCheckpoints },
            lastSeqByRun: { ...state.lastSeqByRun, [runId]: nextSeq },
          };
        });
        break;
      }

      default:
        break;
    }
  },

  handleReconnect: async () => {
    const state = get();
    const shouldResync =
      state.shellLoaded ||
      state.activeRunId !== null ||
      state.runOrder.length > 0 ||
      Object.keys(state.lastSeqByRun).length > 0;
    if (!shouldResync) {
      if (pendingShellLoadOnConnect || state.shellError !== null) {
        pendingShellLoadOnConnect = false;
        await get().loadShellSnapshot();
      }
      return;
    }

    const cursors: Record<string, number> = { ...state.lastSeqByRun };
    hydratedSnapshotRuns.clear();
    inflightSnapshotRuns.clear();
    set((prev) => ({
      resyncAfterSeqByRun: cursors,
      reconnectResyncCount: prev.reconnectResyncCount + 1,
    }));

    await get().loadShellSnapshot();
    const targetRunId = get().focusedRunId ?? get().activeRunId;
    if (targetRunId) {
      await get().openRun(targetRunId);
    }
  },

  reset: () => {
    openRunEpoch += 1;
    shellLoadEpoch += 1;
    snapshotGeneration += 1;
    historyEpochByRun = {};
    pendingShellLoadOnConnect = false;
    inflightSnapshotRuns.clear();
    hydratedSnapshotRuns.clear();
    pendingCommandQueue = [];
    cancelScheduledCommandFlush();
    set(makeInitialState());
  },
}));

// Atomic selector hooks
export function useHarnessProjects(): HarnessProject[] {
  return useHarnessStore((s) => s.projects);
}

export function useHarnessAdapters(): HarnessAdapterInfo[] {
  return useHarnessStore((s) => s.adapters);
}

export function useHarnessActiveProjectPath(): string | null {
  return useHarnessStore((s) => s.activeProjectPath);
}

export function useHarnessSelectedNav(): HarnessNavSection {
  return useHarnessStore((s) => s.selectedNav);
}

export function useHarnessGridFilter(): HarnessGridFilter {
  return useHarnessStore((s) => s.gridFilter);
}

export function useHarnessFocusedRunId(): string | null {
  return useHarnessStore((s) => s.focusedRunId);
}

export function useHarnessSearchQuery(): string {
  return useHarnessStore((s) => s.searchQuery);
}

export function useHarnessLatestCommandItemId(runId: string | null): string | null {
  return useHarnessStore((s) => (runId ? (s.latestCommandItemIdByRun[runId] ?? null) : null));
}

export function useHarnessRun(runId: string | null): HarnessRunSummary | undefined {
  return useHarnessStore((s) => (runId ? s.runsById[runId] : undefined));
}

export function useHarnessRunOrder(): string[] {
  return useHarnessStore((s) => s.runOrder);
}

export function useHarnessActiveRunId(): string | null {
  return useHarnessStore((s) => s.activeRunId);
}

export function useHarnessTimelineItem(itemId: string): HarnessTimelineItem | undefined {
  return useHarnessStore((s) => s.itemsById[itemId]);
}

export function useHarnessRunItemIds(runId: string | null): string[] {
  return useHarnessStore((s) =>
    runId ? (s.itemIdsByRun[runId] ?? EMPTY_STRING_ARRAY) : EMPTY_STRING_ARRAY,
  );
}

export function useHarnessPendingApprovals(runId: string | null): HarnessPendingApproval[] {
  return useHarnessStore((s) =>
    runId ? (s.pendingApprovalsByRun[runId] ?? EMPTY_APPROVALS) : EMPTY_APPROVALS,
  );
}

export function useHarnessCommandBuffer(itemId: string | null): HarnessCommandBuffer | undefined {
  return useHarnessStore((s) => (itemId ? s.commandChunksByItem[itemId] : undefined));
}

export function useHarnessTokenBudget(runId: string | null): HarnessTokenBudget | undefined {
  return useHarnessStore((s) => (runId ? s.tokenBudgetByRun[runId] : undefined));
}

export function useHarnessArtifacts(runId: string | null): Record<string, unknown> | undefined {
  return useHarnessStore((s) => (runId ? s.artifactsByRun[runId] : undefined));
}

export function useHarnessLastSeq(runId: string | null): number {
  return useHarnessStore((s) => (runId ? (s.lastSeqByRun[runId] ?? 0) : 0));
}

export function useHarnessCheckpoints(runId: string | null): HarnessCheckpointItem[] {
  return useHarnessStore((s) =>
    runId ? (s.checkpointsByRun[runId] ?? EMPTY_CHECKPOINTS) : EMPTY_CHECKPOINTS,
  );
}

export function useHarnessCheckpointDiff(runId: string | null): HarnessCheckpointDiffResult | null {
  return useHarnessStore((s) => (runId ? (s.checkpointDiffByRun[runId] ?? null) : null));
}
