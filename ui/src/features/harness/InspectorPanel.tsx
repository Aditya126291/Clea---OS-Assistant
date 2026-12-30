import {
  AlertTriangle,
  Cloud,
  Cpu,
  FileDiff,
  Gauge,
  GitCommitHorizontal,
  Globe,
  Loader2,
  Monitor,
  RotateCcw,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import {
  startTransition,
  useDeferredValue,
  useEffect,
  useMemo,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  useHarnessActiveRunId,
  useHarnessArtifacts,
  useHarnessCheckpointDiff,
  useHarnessCheckpoints,
  useHarnessLastSeq,
  useHarnessRun,
  useHarnessRunItemIds,
  useHarnessStore,
  useHarnessTokenBudget,
} from "@/protocol/harnessStore";
import type { HarnessTimelineItem } from "@/protocol/types";
import {
  parseAndTokenizeDiff,
  shouldUseDiffWorker,
  tokenizeDiffAsync,
  type DiffTokenKind,
  type ParsedDiffResult,
} from "./workers/diffWorker";
import { isAbortError } from "./workers/workerRpc";

export type InspectorTab = "diff" | "refs" | "context";

export interface InspectorPanelProps {
  activeTab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  width: number;
  onClose: () => void;
}

const DEFAULT_LOCAL_CEILING = 12288;
const DEFAULT_LOCAL_WINDOW = 16384;

function formatTokenCount(n: number): string {
  if (n >= 1000) {
    return `${(n / 1000).toFixed(1)}K`;
  }
  return String(n);
}

interface SnapshotRefRow {
  ref: string;
  role: string;
  name: string;
  source: string;
}

function extractRefsFromRun(
  artifacts: Record<string, unknown> | undefined,
  itemIds: string[],
  itemsById: Record<string, HarnessTimelineItem>,
): {
  windowTitle: string | null;
  transport: string | null;
  elementCount: number;
  capturedAt: string | null;
  refs: SnapshotRefRow[];
} {
  const snapshot =
    artifacts &&
    typeof artifacts.latest_ui_snapshot === "object" &&
    artifacts.latest_ui_snapshot !== null
      ? (artifacts.latest_ui_snapshot as Record<string, unknown>)
      : null;

  const refs: SnapshotRefRow[] = [];
  const seen = new Set<string>();
  let fallbackWindowTitle: string | null = null;
  let fallbackTransport: string | null = null;
  let fallbackElementCount: number | null = null;
  let fallbackCapturedAt: string | null = null;

  if (snapshot && Array.isArray(snapshot.elements)) {
    for (const raw of snapshot.elements) {
      if (!raw || typeof raw !== "object") continue;
      const el = raw as Record<string, unknown>;
      const ref = typeof el.ref === "string" ? el.ref : "";
      if (!ref || seen.has(ref)) continue;
      seen.add(ref);
      refs.push({
        ref,
        role: typeof el.role === "string" ? el.role : "element",
        name: typeof el.name === "string" ? el.name : typeof el.text === "string" ? el.text : "",
        source: typeof snapshot.transport === "string" ? snapshot.transport : "snapshot",
      });
    }
  }

  // Scan newest -> oldest so refs from the latest snapshot supersede stale earlier refs.
  for (let i = itemIds.length - 1; i >= 0; i -= 1) {
    const id = itemIds[i];
    const item = itemsById[id];
    if (!item) continue;
    if (
      item.kind !== "browser_action" &&
      item.kind !== "uia_action" &&
      item.kind !== "visual_ground"
    ) {
      continue;
    }
    if (item.result && typeof item.result === "object") {
      const res = item.result as Record<string, unknown>;
      if (item.tool === "ui_snapshot" && fallbackWindowTitle === null) {
        if (typeof res.window_title === "string") fallbackWindowTitle = res.window_title;
        if (typeof res.transport === "string") fallbackTransport = res.transport;
        if (Array.isArray(res.elements)) fallbackElementCount = res.elements.length;
        if (typeof item.updated_at === "string" && item.updated_at) {
          fallbackCapturedAt = item.updated_at;
        }
      }
      if (Array.isArray(res.elements)) {
        for (const raw of res.elements) {
          if (!raw || typeof raw !== "object") continue;
          const el = raw as Record<string, unknown>;
          const ref = typeof el.ref === "string" ? el.ref : "";
          if (!ref || seen.has(ref)) continue;
          seen.add(ref);
          refs.push({
            ref,
            role: typeof el.role === "string" ? el.role : "element",
            name:
              typeof el.name === "string" ? el.name : typeof el.text === "string" ? el.text : "",
            source: typeof res.transport === "string" ? res.transport : item.tool || "snapshot",
          });
        }
      }
      // Extract single ref returned by locate_visual_target (v#) or ui_act
      const resRef = typeof res.ref === "string" ? res.ref : "";
      if (resRef && !seen.has(resRef)) {
        seen.add(resRef);
        refs.push({
          ref: resRef,
          role: typeof res.role === "string" ? res.role : item.kind,
          name:
            (typeof res.matched_label === "string" && res.matched_label) ||
            (typeof res.name === "string" && res.name) ||
            (typeof res.target_description === "string" && res.target_description) ||
            item.tool ||
            item.title ||
            "",
          source: typeof res.transport === "string" ? res.transport : item.tier || item.kind,
        });
      }
    }
    const argRef =
      item.arguments && typeof item.arguments.ref === "string" ? item.arguments.ref : null;
    if (argRef && !seen.has(argRef)) {
      seen.add(argRef);
      refs.push({
        ref: argRef,
        role: item.kind,
        name:
          (typeof item.arguments?.name === "string" && item.arguments.name) ||
          (typeof item.arguments?.action === "string" && item.arguments.action) ||
          item.tool ||
          item.title ||
          "",
        source: item.tier || item.kind,
      });
    }
  }

  return {
    windowTitle:
      snapshot && typeof snapshot.window_title === "string"
        ? snapshot.window_title
        : fallbackWindowTitle,
    transport:
      snapshot && typeof snapshot.transport === "string" ? snapshot.transport : fallbackTransport,
    elementCount:
      snapshot && typeof snapshot.element_count === "number"
        ? snapshot.element_count
        : (fallbackElementCount ?? refs.length),
    capturedAt:
      snapshot && typeof snapshot.captured_at === "string"
        ? snapshot.captured_at
        : fallbackCapturedAt,
    refs,
  };
}

function refBadgeTone(ref: string): string {
  if (ref.startsWith("b")) {
    return "border-blue-500/35 bg-blue-500/10 text-[var(--ring)]";
  }
  if (ref.startsWith("v")) {
    return "border-amber-500/40 bg-amber-500/10 text-[var(--warning)]";
  }
  if (ref.startsWith("o")) {
    return "border-emerald-500/35 bg-emerald-500/10 text-[var(--success)]";
  }
  return "border-[var(--border)] bg-[var(--bg-subtle)] text-[var(--text)]";
}

function tokenToneClass(kind: DiffTokenKind): string {
  switch (kind) {
    case "keyword":
      return "text-[var(--ring)] font-medium";
    case "string":
      return "text-[var(--success)]";
    case "comment":
      return "text-[var(--text-subtle)] italic";
    case "number":
      return "text-[var(--warning)]";
    default:
      return "";
  }
}

function TokenizedDiffBlock({
  entryKey,
  diffText,
  maxHeightClass = "max-h-60",
}: {
  entryKey: string;
  diffText: string;
  maxHeightClass?: string;
}) {
  const needsWorker = shouldUseDiffWorker(diffText);
  const inlineParsed = useMemo(
    () => (needsWorker ? null : parseAndTokenizeDiff(diffText, { tokenizedBy: "inline" })),
    [diffText, needsWorker],
  );
  const [workerState, setWorkerState] = useState<{
    key: string;
    result: ParsedDiffResult | null;
    error: string | null;
  }>({ key: "", result: null, error: null });

  useEffect(() => {
    if (!needsWorker) return;
    const controller = new AbortController();
    tokenizeDiffAsync(diffText, { key: entryKey, signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        setWorkerState({ key: entryKey, result: res, error: null });
      })
      .catch((err) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        setWorkerState({
          key: entryKey,
          result: parseAndTokenizeDiff(diffText, { tokenizedBy: "inline" }),
          error: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      controller.abort();
    };
  }, [diffText, entryKey, needsWorker]);

  const parsed = needsWorker
    ? workerState.key === entryKey
      ? workerState.result
      : null
    : inlineParsed;
  const workerError = needsWorker && workerState.key === entryKey ? workerState.error : null;

  if (needsWorker && !parsed) {
    return (
      <div
        data-testid="diff-worker-loading"
        className="flex items-center gap-2 p-3 text-[11px] text-[var(--text-subtle)]"
      >
        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
        <span>Tokenizing large diff off main thread…</span>
      </div>
    );
  }

  const lines = parsed?.lines ?? [];
  return (
    <div data-tokenized-by={parsed?.tokenizedBy ?? "inline"}>
      {workerError && (
        <div
          role="status"
          data-testid="diff-worker-fallback-note"
          className="border-b border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-[10px] text-[var(--warning)]"
        >
          Worker unavailable ({workerError}); rendered inline.
        </div>
      )}
      {parsed?.tokenizedBy === "worker" && (
        <div
          data-testid="diff-worker-badge"
          className="flex items-center justify-between border-b border-[var(--border)] bg-[var(--bg-subtle)]/60 px-2.5 py-1 text-[10px] text-[var(--text-subtle)]"
        >
          <span>Parsed off-main-thread ({parsed.totalLines} lines)</span>
          <span className="font-mono">
            +{parsed.additions} / -{parsed.deletions}
          </span>
        </div>
      )}
      <pre
        className={cn(maxHeightClass, "overflow-auto p-2.5 font-mono text-[11px] leading-relaxed")}
      >
        {lines.map((line) => (
          <div
            key={line.index}
            className={cn(
              line.kind === "add"
                ? "bg-emerald-500/10 text-[var(--success)]"
                : line.kind === "del"
                  ? "bg-red-500/10 text-[var(--danger)]"
                  : line.kind === "hunk"
                    ? "bg-blue-500/10 text-[var(--ring)]"
                    : line.kind === "header"
                      ? "font-semibold text-[var(--text)]"
                      : "text-[var(--text-muted)]",
            )}
          >
            {line.tokens.length === 1 && line.tokens[0].kind === "plain" ? (
              `${line.prefix}${line.content}`
            ) : line.tokens.length > 0 ? (
              <>
                {line.prefix}
                {line.tokens.map((tok, tIdx) => (
                  <span key={tIdx} className={tokenToneClass(tok.kind)}>
                    {tok.text}
                  </span>
                ))}
              </>
            ) : (
              line.prefix || line.content || " "
            )}
          </div>
        ))}
      </pre>
    </div>
  );
}

function DiffTabContent({ runId }: { runId: string }) {
  const itemIds = useHarnessRunItemIds(runId);
  const rawItemsById = useHarnessStore((s) => s.itemsById);
  const itemsById = useDeferredValue(rawItemsById);
  const selectedItemId = useHarnessStore((s) => s.selectedItemId);
  const artifacts = useHarnessArtifacts(runId);
  const checkpoints = useHarnessCheckpoints(runId);
  const checkpointDiff = useHarnessCheckpointDiff(runId);
  const checkpointDiffLoading = useHarnessStore((s) =>
    Boolean(s.checkpointDiffLoadingByRun[runId]),
  );
  const checkpointDiffLoadingId = useHarnessStore(
    (s) => s.checkpointDiffLoadingIdByRun[runId] ?? null,
  );
  const checkpointDiffError = useHarnessStore((s) => s.checkpointDiffErrorByRun[runId] ?? null);
  const rollbackPending = useHarnessStore((s) => Boolean(s.checkpointRollbackPendingByRun[runId]));
  const rollbackError = useHarnessStore((s) => s.checkpointRollbackErrorByRun[runId] ?? null);
  const loadCheckpointDiff = useHarnessStore((s) => s.loadCheckpointDiff);
  const rollbackCheckpoint = useHarnessStore((s) => s.rollbackCheckpoint);

  const [filterText, setFilterText] = useState("");
  const deferredFilter = useDeferredValue(filterText.trim().toLowerCase());
  const [selectedByRun, setSelectedByRun] = useState<{ runId: string; checkpointId: string }>({
    runId,
    checkpointId: "",
  });
  const [confirmingRollbackKey, setConfirmingRollbackKey] = useState<string | null>(null);
  const [dismissedErrorKey, setDismissedErrorKey] = useState<string | null>(null);
  const [rollbackSuccess, setRollbackSuccess] = useState<{ key: string; message: string } | null>(
    null,
  );

  const selectedCheckpointId = selectedByRun.runId === runId ? selectedByRun.checkpointId : "";
  const activeCheckpoint = useMemo(() => {
    if (checkpoints.length === 0) return null;
    return checkpoints.find((c) => c.checkpoint_id === selectedCheckpointId) ?? checkpoints[0];
  }, [checkpoints, selectedCheckpointId]);

  const activeCheckpointKey = activeCheckpoint ? `${runId}:${activeCheckpoint.checkpoint_id}` : "";
  const activeCheckpointDiff =
    checkpointDiff &&
    activeCheckpoint &&
    (!checkpointDiff.checkpoint_id ||
      checkpointDiff.checkpoint_id === activeCheckpoint.checkpoint_id)
      ? checkpointDiff
      : null;
  const visibleError =
    dismissedErrorKey === activeCheckpointKey ? null : rollbackError || checkpointDiffError;
  const rollbackSuccessMsg =
    rollbackSuccess && rollbackSuccess.key === activeCheckpointKey ? rollbackSuccess.message : null;

  const handleLoadCheckpointDiff = () => {
    if (!activeCheckpoint) return;
    setRollbackSuccess(null);
    setDismissedErrorKey(null);
    void loadCheckpointDiff(runId, activeCheckpoint.checkpoint_id);
  };

  const handleRollbackClick = async () => {
    if (!activeCheckpoint) return;
    if (confirmingRollbackKey !== activeCheckpointKey) {
      setConfirmingRollbackKey(activeCheckpointKey);
      setRollbackSuccess(null);
      setDismissedErrorKey(null);
      return;
    }
    setConfirmingRollbackKey(null);
    setDismissedErrorKey(null);
    const res = await rollbackCheckpoint(runId, activeCheckpoint.checkpoint_id, true);
    if (res?.ok) {
      setRollbackSuccess({
        key: activeCheckpointKey,
        message:
          res.message ||
          (res.rolled_back
            ? `Rolled back to ${res.from_ref}.`
            : "Workspace already matches checkpoint target ref."),
      });
    }
  };

  const diffEntries = useMemo(() => {
    const entries: Array<{ id: string; title: string; path: string; body: string }> = [];
    for (const id of itemIds) {
      const item = itemsById[id];
      if (!item || item.kind !== "file_diff") continue;
      const args = item.arguments;
      const path =
        (args && typeof args.path === "string" && args.path) ||
        (args && typeof args.file_path === "string" && args.file_path) ||
        (args && typeof args.target_path === "string" && args.target_path) ||
        item.title ||
        "file_diff";
      const resObj =
        item.result && typeof item.result === "object"
          ? (item.result as Record<string, unknown>)
          : null;
      const diffText =
        (resObj && typeof resObj.diff === "string" && resObj.diff) ||
        (resObj && typeof resObj.patch === "string" && resObj.patch) ||
        (resObj && typeof resObj.unified_diff === "string" && resObj.unified_diff) ||
        item.text ||
        JSON.stringify(item.arguments ?? {}, null, 2);
      entries.push({
        id: item.item_id,
        title: item.title || item.tool || "File Change",
        path,
        body: diffText,
      });
    }
    if (artifacts && typeof artifacts.latest_diff === "string" && artifacts.latest_diff.trim()) {
      entries.push({
        id: "artifact-latest-diff",
        title: "Workspace Diff",
        path: "workspace",
        body: artifacts.latest_diff,
      });
    }
    if (!deferredFilter) return entries;
    return entries.filter(
      (e) =>
        e.path.toLowerCase().includes(deferredFilter) ||
        e.title.toLowerCase().includes(deferredFilter) ||
        e.body.toLowerCase().includes(deferredFilter),
    );
  }, [itemIds, itemsById, artifacts, deferredFilter]);

  const isLoadingActiveCheckpoint =
    checkpointDiffLoading &&
    (!checkpointDiffLoadingId || checkpointDiffLoadingId === activeCheckpoint?.checkpoint_id);

  const isConfirmingRollback =
    Boolean(activeCheckpoint) && confirmingRollbackKey === activeCheckpointKey;

  return (
    <div className="flex h-full flex-col gap-3">
      {checkpoints.length > 0 && activeCheckpoint && (
        <div
          data-testid="inspector-checkpoint-controls"
          className="space-y-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-1.5 font-medium text-[var(--text)]">
              <GitCommitHorizontal className="h-3.5 w-3.5 text-[var(--ring)]" aria-hidden="true" />
              <span>Git Checkpoints ({checkpoints.length})</span>
            </span>
            <Badge variant="neutral" className="font-mono text-[10px]">
              t{activeCheckpoint.turn_index}
            </Badge>
          </div>

          <select
            aria-label="Select git checkpoint"
            value={activeCheckpoint.checkpoint_id}
            onChange={(e) => {
              const nextId = e.target.value;
              setSelectedByRun({ runId, checkpointId: nextId });
              setConfirmingRollbackKey(null);
              setDismissedErrorKey(`${runId}:${nextId}`);
            }}
            className="h-7 w-full rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 text-[11px] font-mono text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            {checkpoints.map((ckpt) => (
              <option key={ckpt.checkpoint_id} value={ckpt.checkpoint_id}>
                t{ckpt.turn_index} · {ckpt.changed_files?.length ?? 0} file(s) ·{" "}
                {ckpt.diff_stat || ckpt.checkpoint_id}
              </option>
            ))}
          </select>

          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              size="sm"
              variant="outline"
              disabled={isLoadingActiveCheckpoint}
              onClick={handleLoadCheckpointDiff}
              className="h-6.5 px-2 text-[11px]"
            >
              {isLoadingActiveCheckpoint ? "Loading…" : "View diff"}
            </Button>
            {isConfirmingRollback ? (
              <>
                <Button
                  size="sm"
                  variant="destructive"
                  disabled={rollbackPending}
                  onClick={() => void handleRollbackClick()}
                  data-testid="checkpoint-rollback-confirm-btn"
                  className="h-6.5 gap-1 px-2 text-[11px]"
                >
                  <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                  Confirm rollback
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={rollbackPending}
                  onClick={() => {
                    setConfirmingRollbackKey(null);
                    setDismissedErrorKey(activeCheckpointKey);
                  }}
                  className="h-6.5 px-2 text-[11px]"
                >
                  Cancel
                </Button>
              </>
            ) : (
              <Button
                size="sm"
                variant="outline"
                disabled={rollbackPending}
                onClick={() => void handleRollbackClick()}
                data-testid="checkpoint-rollback-btn"
                className="h-6.5 gap-1 border-red-500/35 px-2 text-[11px] text-[var(--danger)] hover:bg-red-500/10"
              >
                <RotateCcw className="h-3 w-3" aria-hidden="true" />
                Rollback
              </Button>
            )}
          </div>

          {isConfirmingRollback && (
            <div
              role="alert"
              data-testid="checkpoint-rollback-warning"
              className="rounded border border-red-500/35 bg-red-500/10 px-2 py-1.5 text-[11px] text-[var(--danger)]"
            >
              Destructive: restores {activeCheckpoint.changed_files?.length ?? 0} file(s) to{" "}
              <code className="font-mono">{activeCheckpoint.from_ref}</code>. Click{" "}
              <strong>Confirm rollback</strong> to proceed.
            </div>
          )}

          {rollbackSuccessMsg && (
            <div className="rounded border border-emerald-500/35 bg-emerald-500/10 px-2 py-1.5 text-[11px] text-[var(--success)]">
              {rollbackSuccessMsg}
            </div>
          )}
          {visibleError && (
            <div
              role="alert"
              className="rounded border border-red-500/35 bg-red-500/10 px-2 py-1.5 text-[11px] text-[var(--danger)]"
            >
              {visibleError}
            </div>
          )}

          {activeCheckpointDiff && activeCheckpointDiff.diff && (
            <div
              data-testid="inspector-checkpoint-diff"
              className="overflow-hidden rounded-md border border-[var(--border)] bg-[var(--surface)]"
            >
              <div className="flex items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-subtle)] px-2.5 py-1 text-[10px]">
                <span className="truncate font-mono text-[var(--text)]">
                  {activeCheckpointDiff.from_ref}..{activeCheckpointDiff.to_ref}
                </span>
                {activeCheckpointDiff.truncated && <Badge variant="warning">Truncated</Badge>}
              </div>
              <TokenizedDiffBlock
                entryKey={`ckpt:${runId}:${activeCheckpointDiff.checkpoint_id ?? "latest"}`}
                diffText={activeCheckpointDiff.diff}
                maxHeightClass="max-h-72"
              />
            </div>
          )}
        </div>
      )}

      <div className="relative">
        <Search
          className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[var(--text-subtle)]"
          aria-hidden="true"
        />
        <input
          type="search"
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
          placeholder="Filter diffs by file or text…"
          aria-label="Filter diffs"
          className="h-7.5 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] pl-8 pr-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
        />
      </div>

      {diffEntries.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center rounded-lg border border-dashed border-[var(--border)] px-4 py-8 text-center text-xs text-[var(--text-subtle)]">
          <FileDiff className="mb-2 h-5 w-5 opacity-60" aria-hidden="true" />
          <p className="font-medium text-[var(--text-muted)]">No file diffs captured yet</p>
          <p className="mt-1 text-[11px]">
            Workspace edits from <code className="font-mono">manage_file</code> appear here.
          </p>
        </div>
      ) : (
        <div className="space-y-2.5">
          {diffEntries.map((entry) => (
            <div
              key={entry.id}
              data-selected={selectedItemId === entry.id ? "true" : undefined}
              className={cn(
                "overflow-hidden rounded-lg border bg-[var(--bg)]",
                selectedItemId === entry.id
                  ? "border-[var(--ring)] ring-1 ring-[var(--ring)]/30"
                  : "border-[var(--border)]",
              )}
            >
              <div className="flex items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-[11px]">
                <span className="truncate font-mono font-medium text-[var(--text)]">
                  {entry.path}
                </span>
                <Badge variant="neutral">{entry.title}</Badge>
              </div>
              <TokenizedDiffBlock entryKey={`diff:${runId}:${entry.id}`} diffText={entry.body} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function ScreenRefsTabContent({ runId }: { runId: string }) {
  const itemIds = useHarnessRunItemIds(runId);
  const rawItemsById = useHarnessStore((s) => s.itemsById);
  const itemsById = useDeferredValue(rawItemsById);
  const artifacts = useHarnessArtifacts(runId);
  const [filterText, setFilterText] = useState("");
  const deferredFilter = useDeferredValue(filterText.trim().toLowerCase());

  const { windowTitle, transport, elementCount, capturedAt, refs } = useMemo(
    () => extractRefsFromRun(artifacts, itemIds, itemsById),
    [artifacts, itemIds, itemsById],
  );

  const filteredRefs = useMemo(() => {
    if (!deferredFilter) return refs;
    return refs.filter(
      (r) =>
        r.ref.toLowerCase().includes(deferredFilter) ||
        r.role.toLowerCase().includes(deferredFilter) ||
        r.name.toLowerCase().includes(deferredFilter) ||
        r.source.toLowerCase().includes(deferredFilter),
    );
  }, [refs, deferredFilter]);

  return (
    <div className="flex h-full flex-col gap-3">
      <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs">
        <div className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-1.5 font-medium text-[var(--text)]">
            {transport === "mv3_extension" || transport === "cdp" ? (
              <Globe className="h-3.5 w-3.5 text-[var(--ring)]" aria-hidden="true" />
            ) : (
              <Monitor className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
            )}
            <span className="truncate">{windowTitle || "Latest UI Snapshot"}</span>
          </span>
          {transport && (
            <Badge variant="neutral" className="font-mono shrink-0">
              {transport}
            </Badge>
          )}
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[11px] text-[var(--text-subtle)]">
          <span>{elementCount} interactive refs</span>
          {capturedAt && <span className="font-mono text-[10px]">{capturedAt.slice(11, 19)}</span>}
        </div>
      </div>

      <div className="relative">
        <Search
          className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[var(--text-subtle)]"
          aria-hidden="true"
        />
        <input
          type="search"
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
          placeholder="Filter refs (b#, e#, o#, v#, role)…"
          aria-label="Filter DOM and UIA refs"
          className="h-7.5 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] pl-8 pr-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
        />
      </div>

      {filteredRefs.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center rounded-lg border border-dashed border-[var(--border)] px-4 py-8 text-center text-xs text-[var(--text-subtle)]">
          <Monitor className="mb-2 h-5 w-5 opacity-60" aria-hidden="true" />
          <p className="font-medium text-[var(--text-muted)]">No DOM / UIA refs captured</p>
          <p className="mt-1 text-[11px]">
            Browser (<code className="font-mono">b#</code>), UIA (
            <code className="font-mono">e#</code>), OCR (<code className="font-mono">o#</code>), and
            visual (<code className="font-mono">v#</code>) refs populate live during execution.
          </p>
        </div>
      ) : (
        <ul className="space-y-1.5" aria-label="DOM and UIA refs">
          {filteredRefs.map((entry) => (
            <li
              key={entry.ref}
              className="flex items-center justify-between gap-2 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1.5 text-xs"
            >
              <div className="flex min-w-0 items-center gap-2">
                <code
                  className={cn(
                    "shrink-0 rounded border px-1.5 py-0.5 font-mono text-[11px] font-semibold",
                    refBadgeTone(entry.ref),
                  )}
                >
                  {entry.ref}
                </code>
                <span className="truncate text-[var(--text)]">{entry.name || entry.role}</span>
              </div>
              <Badge variant="neutral" className="shrink-0 font-mono text-[10px]">
                {entry.role}
              </Badge>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function formatRuntimeModelLabel(
  adapter: string | undefined,
  providerRoute: string,
  activeModel: string | null | undefined,
  localWindow: number,
): { label: string; isLocal16k: boolean } {
  const cleanModel = (activeModel ?? "").trim();
  const routeLow = providerRoute.toLowerCase();
  const isCloudRoute = routeLow.includes("cloud") || routeLow.includes("gemini");
  const windowLabel = `${Math.max(1, Math.round(localWindow / 1024))}K Context`;

  switch (adapter) {
    case "antigravity":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "agy"
            ? `Antigravity (${cleanModel})`
            : "Antigravity (agy)",
        isLocal16k: false,
      };
    case "antigravity_ssh":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "ssh" && cleanModel.toLowerCase() !== "agy"
            ? `Antigravity SSH (${cleanModel})`
            : "Antigravity (SSH · agy)",
        isLocal16k: false,
      };
    case "claude_code":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "claude"
            ? `Claude Code (${cleanModel})`
            : "Claude Code (claude)",
        isLocal16k: false,
      };
    case "codex":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "codex"
            ? `Codex (${cleanModel})`
            : "Codex (codex)",
        isLocal16k: false,
      };
    case "gemini_cli":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "gemini"
            ? `Gemini CLI (${cleanModel})`
            : "Gemini CLI (gemini)",
        isLocal16k: false,
      };
    case "opencode":
      return {
        label:
          cleanModel && cleanModel.toLowerCase() !== "opencode"
            ? `OpenCode (${cleanModel})`
            : "OpenCode (opencode)",
        isLocal16k: false,
      };
    case "clea_local":
    default:
      if (isCloudRoute) {
        return {
          label: cleanModel ? `Gemini Cloud (${cleanModel})` : "Gemini Cloud",
          isLocal16k: false,
        };
      }
      return {
        label: `${cleanModel || "qwen3.5:4b"} · ${windowLabel}`,
        isLocal16k: true,
      };
  }
}

function ContextBudgetTabContent({ runId }: { runId: string }) {
  const run = useHarnessRun(runId);
  const budget = useHarnessTokenBudget(runId);
  const lastSeq = useHarnessLastSeq(runId);

  const inputTokens = budget?.input_tokens ?? run?.input_tokens ?? 0;
  const outputTokens = budget?.output_tokens ?? run?.output_tokens ?? 0;
  const cloudTokens = budget?.cloud_tokens ?? run?.cloud_tokens ?? 0;
  const cumulativeTotal = inputTokens + outputTokens;
  const lastHopInput = budget?.last_hop_input_tokens ?? run?.last_hop_input_tokens ?? 0;
  const lastHopOutput = budget?.last_hop_output_tokens ?? run?.last_hop_output_tokens ?? 0;
  const hasExplicitLastHop = lastHopInput > 0 || lastHopOutput > 0;
  const effectiveContextInput = hasExplicitLastHop ? lastHopInput : inputTokens;
  const effectiveContextOutput = hasExplicitLastHop ? lastHopOutput : outputTokens;
  const localCeiling = budget?.local_ceiling_tokens ?? DEFAULT_LOCAL_CEILING;
  const localWindow = budget?.local_context_window ?? DEFAULT_LOCAL_WINDOW;

  const windowPct = Math.min(
    100,
    Math.round((effectiveContextInput / Math.max(1, localWindow)) * 100),
  );
  const ceilingMarkerPct = Math.min(
    100,
    Math.round((localCeiling / Math.max(1, localWindow)) * 100),
  );
  const ceilingPct = Math.min(
    100,
    Math.round((effectiveContextInput / Math.max(1, localCeiling)) * 100),
  );
  const barTone =
    ceilingPct >= 85
      ? "bg-[var(--danger)]"
      : ceilingPct >= 60
        ? "bg-[var(--warning)]"
        : "bg-[var(--success)]";

  const providerRoute = run?.provider_route || "local";
  const isCloudActive =
    providerRoute.toLowerCase().includes("cloud") || providerRoute.toLowerCase().includes("gemini");
  const runtimeInfo = formatRuntimeModelLabel(
    run?.adapter,
    providerRoute,
    run?.active_model,
    localWindow,
  );
  const windowShort = `${Math.max(1, Math.round(localWindow / 1024))}K`;
  // Approximate cloud flash cost indicator ($0.15 / 1M blended estimate for quick glance)
  const estCloudUsd = ((cloudTokens / 1_000_000) * 0.15).toFixed(4);

  return (
    <div className="space-y-3 text-xs">
      <div
        data-testid="inspector-local-context-card"
        className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 space-y-2.5"
      >
        <div className="flex items-center justify-between gap-2">
          <div
            data-testid="inspector-runtime-label"
            className="flex min-w-0 items-center gap-1.5 font-medium text-[var(--text)]"
          >
            <Cpu className="h-3.5 w-3.5 shrink-0 text-[var(--ring)]" aria-hidden="true" />
            <span className="truncate">{runtimeInfo.label}</span>
          </div>
          {runtimeInfo.isLocal16k ? (
            <Badge variant={ceilingPct >= 85 ? "danger" : ceilingPct >= 60 ? "warning" : "success"}>
              {windowPct}% of {windowShort}
            </Badge>
          ) : (
            <Badge variant="neutral">{formatTokenCount(effectiveContextInput)} hop</Badge>
          )}
        </div>

        {runtimeInfo.isLocal16k && (
          <div
            role="progressbar"
            aria-label="Last-hop context utilization"
            aria-valuemin={0}
            aria-valuemax={localWindow}
            aria-valuenow={Math.min(effectiveContextInput, localWindow)}
            aria-valuetext={`${formatTokenCount(effectiveContextInput)} of ${formatTokenCount(localWindow)} tokens (${windowPct}%)`}
            className="relative h-2 w-full overflow-hidden rounded-full border border-[var(--border)] bg-[var(--bg-subtle)]"
          >
            <div
              className={cn("h-full transition-all", barTone)}
              style={{ width: `${windowPct}%` }}
            />
            <div
              aria-hidden="true"
              title={`Local prompt ceiling (${formatTokenCount(localCeiling)} tokens)`}
              style={{ left: `${ceilingMarkerPct}%` }}
              className="pointer-events-none absolute top-0 bottom-0 w-0.5 bg-[var(--text-subtle)]/70"
            />
          </div>
        )}

        <div className="grid grid-cols-2 gap-2 text-[11px]">
          <div
            data-testid="inspector-last-hop-tokens"
            className="rounded border border-[var(--border)] bg-[var(--surface)] px-2 py-1.5"
          >
            <div className="text-[10px] text-[var(--text-subtle)]">Last Hop Context</div>
            <div className="mt-0.5 font-mono font-medium text-[var(--text)]">
              {runtimeInfo.isLocal16k
                ? `${formatTokenCount(effectiveContextInput)} / ${formatTokenCount(localCeiling)}`
                : `${formatTokenCount(effectiveContextInput)} in · ${formatTokenCount(effectiveContextOutput)} out`}
            </div>
          </div>
          <div
            data-testid="inspector-cumulative-tokens"
            className="rounded border border-[var(--border)] bg-[var(--surface)] px-2 py-1.5"
          >
            <div className="text-[10px] text-[var(--text-subtle)]">Cumulative Run Tokens</div>
            <div className="mt-0.5 font-mono font-medium text-[var(--text)]">
              {formatTokenCount(cumulativeTotal)} ({formatTokenCount(inputTokens)} in ·{" "}
              {formatTokenCount(outputTokens)} out)
            </div>
          </div>
        </div>
      </div>

      <div
        data-testid="inspector-cloud-spend-card"
        className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 space-y-2"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 font-medium text-[var(--text)]">
            <Cloud className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
            <span>Cloud Spend Meter</span>
          </div>
          <Badge variant={cloudTokens > 0 ? "warning" : "success"}>
            {cloudTokens > 0 ? `${formatTokenCount(cloudTokens)} tok` : "$0 Local"}
          </Badge>
        </div>
        <div className="flex items-center justify-between text-[11px] text-[var(--text-subtle)]">
          <span>Active Route</span>
          <span className="inline-flex items-center gap-1 font-mono text-[var(--text)]">
            {isCloudActive && (
              <Sparkles className="h-3 w-3 text-[var(--warning)]" aria-hidden="true" />
            )}
            {providerRoute}
          </span>
        </div>
        <div className="flex items-center justify-between text-[11px] text-[var(--text-subtle)]">
          <span>Est. Cloud Spend</span>
          <span className="font-mono text-[var(--text)]">
            {cloudTokens > 0 ? `~$${estCloudUsd}` : "$0.0000"}
          </span>
        </div>
      </div>

      {run && (
        <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 space-y-1.5 text-[11px]">
          <div className="font-semibold uppercase tracking-wider text-[10px] text-[var(--text-subtle)]">
            Run Telemetry
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[var(--text-subtle)]">Mode</span>
            <span className="font-mono text-[var(--text)]">
              {run.interaction_mode ?? "execute"} · {run.permission_mode ?? "supervised"}
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[var(--text-subtle)]">Route Policy</span>
            <span className="font-mono text-[var(--text)]">{run.model_route ?? "auto"}</span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[var(--text-subtle)]">Verification</span>
            <span className="font-mono text-[var(--text)]">
              {run.verification_scope ?? "dispatch_only"}
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[var(--text-subtle)]">Sequence Cursor</span>
            <span className="font-mono text-[var(--text)]">seq #{lastSeq}</span>
          </div>
        </div>
      )}
    </div>
  );
}

const TABS: Array<{ id: InspectorTab; label: string; icon: typeof FileDiff }> = [
  { id: "diff", label: "Diff", icon: FileDiff },
  { id: "refs", label: "Screen / Refs", icon: Monitor },
  { id: "context", label: "Context", icon: Gauge },
];

export function InspectorPanel({ activeTab, onTabChange, width, onClose }: InspectorPanelProps) {
  const activeRunId = useHarnessActiveRunId();

  const handleSelectTab = (tab: InspectorTab) => {
    startTransition(() => {
      onTabChange(tab);
    });
  };

  const handleTabKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    const idx = TABS.findIndex((t) => t.id === activeTab);
    if (idx === -1) return;
    if (e.key === "ArrowRight") {
      e.preventDefault();
      handleSelectTab(TABS[(idx + 1) % TABS.length].id);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      handleSelectTab(TABS[(idx - 1 + TABS.length) % TABS.length].id);
    }
  };

  return (
    <aside
      aria-label="Run inspector"
      data-testid="harness-inspector-panel"
      style={{ width: `${width}px` }}
      className="flex h-full shrink-0 flex-col border-l border-[var(--border)] bg-[var(--surface)]"
    >
      <div className="flex shrink-0 items-center justify-between gap-1 border-b border-[var(--border)] px-2 py-2">
        <div
          role="tablist"
          aria-label="Inspector sections"
          onKeyDown={handleTabKeyDown}
          className="flex items-center gap-1"
        >
          {TABS.map((tab) => {
            const Icon = tab.icon;
            const selected = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={selected}
                onClick={() => handleSelectTab(tab.id)}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium transition-colors cursor-pointer",
                  selected
                    ? "bg-[var(--bg-subtle)] text-[var(--text)] border border-[var(--border)]"
                    : "text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]/60 hover:text-[var(--text)] border border-transparent",
                )}
              >
                <Icon className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tab.label}</span>
              </button>
            );
          })}
        </div>
        <Button
          size="icon"
          variant="ghost"
          onClick={onClose}
          aria-label="Close inspector"
          className="h-6 w-6"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>
      </div>

      <div
        role="tabpanel"
        aria-label={`${TABS.find((t) => t.id === activeTab)?.label ?? "Inspector"} panel`}
        className="min-h-0 flex-1 overflow-y-auto p-3"
      >
        {!activeRunId ? (
          <div className="flex h-full flex-col items-center justify-center text-center text-xs text-[var(--text-subtle)]">
            <Gauge className="mb-2 h-5 w-5 opacity-60" aria-hidden="true" />
            <p className="font-medium text-[var(--text-muted)]">No run selected</p>
            <p className="mt-1 text-[11px]">
              Select or start a run to inspect diffs, live DOM/UIA refs, and token budgets.
            </p>
          </div>
        ) : activeTab === "diff" ? (
          <DiffTabContent runId={activeRunId} />
        ) : activeTab === "refs" ? (
          <ScreenRefsTabContent runId={activeRunId} />
        ) : (
          <ContextBudgetTabContent runId={activeRunId} />
        )}
      </div>
    </aside>
  );
}
