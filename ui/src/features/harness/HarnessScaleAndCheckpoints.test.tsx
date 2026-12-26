import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CleaClient } from "@/protocol/client";
import { setHarnessClient, useHarnessStore } from "@/protocol/harnessStore";
import type {
  HarnessCheckpointItem,
  HarnessRunSummary,
  HarnessTimelineItem,
} from "@/protocol/types";
import { ExecutionTimeline, TIMELINE_VIRTUALIZATION_THRESHOLD } from "./ExecutionTimeline";
import { InspectorPanel } from "./InspectorPanel";
import { setDiffWorkerClientForTesting } from "./workers/diffWorker";
import { WorkerRpcClient } from "./workers/workerRpc";

function makeRun(overrides: Partial<HarnessRunSummary> = {}): HarnessRunSummary {
  return {
    run_id: "run-scale",
    title: "Scale & Checkpoints Run",
    status: "succeeded",
    interaction_mode: "execute",
    permission_mode: "auto_safe",
    model_route: "auto",
    provider_route: "local",
    workspace_path: "/repo",
    branch_name: "feat/pr4",
    goal: "Modify large file",
    steps_taken: 120,
    max_steps: 20,
    goal_verified: true,
    verification_scope: "in_app_view",
    input_tokens: 2400,
    output_tokens: 300,
    cloud_tokens: 0,
    latest_seq: 120,
    ...overrides,
  };
}

function makeCheckpoint(overrides: Partial<HarnessCheckpointItem> = {}): HarnessCheckpointItem {
  return {
    checkpoint_id: "ckpt-1-deadbeef",
    run_id: "run-scale",
    turn_index: 1,
    from_ref: "refs/clea/checkpoints/run-scale/t0",
    to_ref: "refs/clea/checkpoints/run-scale/t1",
    diff_stat: "1 file changed, 520 insertions(+)",
    changed_files: ["src/big.ts"],
    created_at: "2026-12-26T00:00:00.000Z",
    ...overrides,
  };
}

describe("PR 4 Frontend Scale, Diff Worker & Checkpoints", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    useHarnessStore.getState().reset();
    setHarnessClient(null);
    setDiffWorkerClientForTesting(null);
  });

  afterEach(() => {
    setHarnessClient(null);
    setDiffWorkerClientForTesting(null);
  });

  it("virtualizes timelines >100 items while preserving upward pagination and memo isolation", () => {
    const totalItems = TIMELINE_VIRTUALIZATION_THRESHOLD + 40; // 140
    const itemsById: Record<string, HarnessTimelineItem> = {};
    const itemIds: string[] = [];
    for (let i = 0; i < totalItems; i += 1) {
      const id = `item-${i}`;
      itemIds.push(id);
      itemsById[id] = {
        item_id: id,
        kind: "tool_call",
        seq: i + 1,
        status: "completed",
        title: `step_${i}`,
        text: `Executed step ${i}`,
      };
    }

    useHarnessStore.setState({
      activeRunId: "run-scale",
      runsById: { "run-scale": makeRun() },
      runOrder: ["run-scale"],
      itemsById,
      itemIdsByRun: { "run-scale": itemIds },
      hasOlderByRun: { "run-scale": true },
      nextBeforeSeqByRun: { "run-scale": 10 },
      historyStatusByRun: { "run-scale": "idle" },
    });

    const onRender = vi.fn();
    render(
      <Profiler id="timeline" onRender={onRender}>
        <ExecutionTimeline
          onSelectItem={vi.fn()}
          onApprovePlan={vi.fn()}
          onOpenCommandOutput={vi.fn()}
          onInspectDiff={vi.fn()}
        />
      </Profiler>,
    );

    const timeline = screen.getByTestId("harness-execution-timeline");
    expect(timeline).toHaveAttribute("data-virtualized", "true");
    const renderedCount = Number(timeline.getAttribute("data-rendered-count"));
    expect(renderedCount).toBeGreaterThan(0);
    expect(renderedCount).toBeLessThan(totalItems);
    expect(screen.getByTestId("harness-history-pagination")).toBeInTheDocument();
    expect(screen.getByTestId("harness-virtual-spacer-bottom")).toBeInTheDocument();

    // Streaming delta into an off-screen item triggers ZERO commits in the visible window
    const rendersBeforeOffscreen = onRender.mock.calls.length;
    act(() => {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.item_delta",
        data: {
          run_id: "run-scale",
          seq: 141,
          item_id: "item-139",
          field: "text",
          delta: " offscreen",
        },
      });
    });
    expect(onRender.mock.calls.length).toBe(rendersBeforeOffscreen);

    // Streaming delta into a visible item commits once for that leaf row only
    act(() => {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.item_delta",
        data: {
          run_id: "run-scale",
          seq: 142,
          item_id: "item-0",
          field: "text",
          delta: " more text",
        },
      });
    });
    expect(timeline.getAttribute("data-virtualized")).toBe("true");
    expect(onRender.mock.calls.length).toBe(rendersBeforeOffscreen + 1);
    expect(screen.getByText(/Executed step 0 more text/)).toBeInTheDocument();
  });

  it("hides stale checkpoint diff when switching checkpoints and ignores out-of-order responses", async () => {
    let resolveFirst!: (val: unknown) => void;
    const requestSpy = vi.fn((method: string, params: Record<string, unknown>) => {
      if (method === "harness.checkpoint_diff") {
        if (params.checkpoint_id === "ckpt-1") {
          return new Promise((res) => {
            resolveFirst = res;
          });
        }
        return Promise.resolve({
          ok: true,
          run_id: "run-scale",
          checkpoint_id: "ckpt-2",
          from_ref: "refs/clea/checkpoints/run-scale/t1",
          to_ref: "refs/clea/checkpoints/run-scale/t2",
          diff: "+line from ckpt-2\n",
          diff_stat: "1 file changed",
          changed_files: ["b.ts"],
          total_lines: 1,
          truncated: false,
        });
      }
      throw new Error(`Unexpected method: ${method}`);
    });
    setHarnessClient({ isConnected: true, request: requestSpy } as unknown as CleaClient);

    useHarnessStore.setState({
      activeRunId: "run-scale",
      runsById: { "run-scale": makeRun() },
      runOrder: ["run-scale"],
      checkpointsByRun: {
        "run-scale": [
          makeCheckpoint({ checkpoint_id: "ckpt-2", turn_index: 2 }),
          makeCheckpoint({ checkpoint_id: "ckpt-1", turn_index: 1 }),
        ],
      },
    });

    render(<InspectorPanel activeTab="diff" onTabChange={vi.fn()} width={360} onClose={vi.fn()} />);

    const select = screen.getByLabelText("Select git checkpoint");
    fireEvent.change(select, { target: { value: "ckpt-1" } });
    fireEvent.click(screen.getByRole("button", { name: "View diff" }));

    // Switch to ckpt-2 and load its diff BEFORE ckpt-1 resolves
    fireEvent.change(select, { target: { value: "ckpt-2" } });
    fireEvent.click(screen.getByRole("button", { name: "View diff" }));
    await waitFor(() => {
      expect(screen.getByTestId("inspector-checkpoint-diff").textContent).toContain(
        "+line from ckpt-2",
      );
    });

    // Late ckpt-1 response must be discarded
    await act(async () => {
      resolveFirst({
        ok: true,
        run_id: "run-scale",
        checkpoint_id: "ckpt-1",
        from_ref: "refs/clea/checkpoints/run-scale/t0",
        to_ref: "refs/clea/checkpoints/run-scale/t1",
        diff: "+stale ckpt-1\n",
        diff_stat: "1 file changed",
        changed_files: ["a.ts"],
        total_lines: 1,
        truncated: false,
      });
    });
    expect(screen.getByTestId("inspector-checkpoint-diff").textContent).toContain(
      "+line from ckpt-2",
    );
    expect(screen.getByTestId("inspector-checkpoint-diff").textContent).not.toContain(
      "stale ckpt-1",
    );

    // Switching back to ckpt-1 hides ckpt-2's diff until loaded
    fireEvent.change(select, { target: { value: "ckpt-1" } });
    expect(screen.queryByTestId("inspector-checkpoint-diff")).not.toBeInTheDocument();
  });

  it("handles harness.checkpoint_captured, routes >500-line diffs through diffWorker, and requires two-click rollback", async () => {
    const largeDiff = [
      "diff --git a/src/big.ts b/src/big.ts",
      "--- a/src/big.ts",
      "+++ b/src/big.ts",
      "@@ -1,1 +1,520 @@",
      ...Array.from({ length: 520 }, (_, i) => `+const v${i} = ${i};`),
    ].join("\n");

    const requestSpy = vi.fn(async (method: string, params: Record<string, unknown>) => {
      if (method === "harness.checkpoint_diff") {
        return {
          ok: true,
          run_id: String(params.run_id),
          checkpoint_id: String(params.checkpoint_id),
          from_ref: "refs/clea/checkpoints/run-scale/t0",
          to_ref: "refs/clea/checkpoints/run-scale/t1",
          diff: largeDiff,
          diff_stat: "1 file changed, 520 insertions(+)",
          changed_files: ["src/big.ts"],
          total_lines: 524,
          truncated: false,
        };
      }
      if (method === "harness.checkpoint_rollback") {
        return {
          ok: true,
          run_id: String(params.run_id),
          checkpoint_id: String(params.checkpoint_id),
          from_ref: "refs/clea/checkpoints/run-scale/t0",
          to_ref: "refs/clea/checkpoints/run-scale/t1",
          rolled_back: true,
          restored_files: ["src/big.ts"],
          message: "Rolled back 1 file(s).",
        };
      }
      throw new Error(`Unexpected method: ${method}`);
    });

    setHarnessClient({ isConnected: true, request: requestSpy } as unknown as CleaClient);

    const workerFallbackSpy = vi.fn((_method: string, payload: unknown) => {
      const text = (payload as { diffText: string }).diffText;
      return {
        lines: text.split("\n").map((raw, index) => ({
          index,
          kind: raw.startsWith("+") ? "add" : "context",
          oldLine: null,
          newLine: index + 1,
          prefix: "",
          content: raw,
          tokens: [{ kind: "plain", text: raw }],
        })),
        additions: 520,
        deletions: 0,
        totalLines: text.split("\n").length,
        tokenizedBy: "worker" as const,
      };
    });
    setDiffWorkerClientForTesting(
      new WorkerRpcClient({
        createWorker: () => null,
        fallback: workerFallbackSpy,
      }),
    );

    useHarnessStore.setState({
      activeRunId: "run-scale",
      runsById: { "run-scale": makeRun() },
      runOrder: ["run-scale"],
    });

    act(() => {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.checkpoint_captured",
        data: {
          run_id: "run-scale",
          seq: 121,
          checkpoint: makeCheckpoint(),
        },
      });
    });

    expect(useHarnessStore.getState().checkpointsByRun["run-scale"]).toHaveLength(1);

    render(<InspectorPanel activeTab="diff" onTabChange={vi.fn()} width={360} onClose={vi.fn()} />);

    // Load large checkpoint diff -> routes through worker RPC
    fireEvent.click(screen.getByRole("button", { name: "View diff" }));
    await waitFor(() => {
      expect(screen.getByTestId("diff-worker-badge")).toBeInTheDocument();
    });
    expect(workerFallbackSpy).toHaveBeenCalledTimes(1);
    expect(requestSpy).toHaveBeenCalledWith("harness.checkpoint_diff", {
      run_id: "run-scale",
      checkpoint_id: "ckpt-1-deadbeef",
      max_lines: 4000,
    });

    // Two-click destructive rollback: first click only opens confirmation warning
    fireEvent.click(screen.getByTestId("checkpoint-rollback-btn"));
    expect(screen.getByTestId("checkpoint-rollback-warning")).toBeInTheDocument();
    expect(requestSpy.mock.calls.filter(([m]) => m === "harness.checkpoint_rollback")).toHaveLength(
      0,
    );

    // Second click sends confirm: true
    fireEvent.click(screen.getByTestId("checkpoint-rollback-confirm-btn"));
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith("harness.checkpoint_rollback", {
        run_id: "run-scale",
        checkpoint_id: "ckpt-1-deadbeef",
        confirm: true,
        expected_current_ref: null,
      });
    });
  });

  it("displays confirmation message on no-op rollback (ok: true, rolled_back: false)", async () => {
    const requestSpy = vi.fn(async (method: string) => {
      if (method === "harness.checkpoint_rollback") {
        return {
          ok: true,
          run_id: "run-scale",
          checkpoint_id: "ckpt-1-deadbeef",
          from_ref: "refs/clea/checkpoints/run-scale/t0",
          to_ref: "refs/clea/checkpoints/run-scale/t1",
          rolled_back: false,
          restored_files: [],
          message: "Workspace already matches checkpoint target ref.",
        };
      }
      throw new Error(`Unexpected method: ${method}`);
    });
    setHarnessClient({ isConnected: true, request: requestSpy } as unknown as CleaClient);

    useHarnessStore.setState({
      activeRunId: "run-scale",
      runsById: { "run-scale": makeRun() },
      runOrder: ["run-scale"],
      checkpointsByRun: { "run-scale": [makeCheckpoint()] },
    });

    render(<InspectorPanel activeTab="diff" onTabChange={vi.fn()} width={360} onClose={vi.fn()} />);

    fireEvent.click(screen.getByTestId("checkpoint-rollback-btn"));
    fireEvent.click(screen.getByTestId("checkpoint-rollback-confirm-btn"));
    await waitFor(() => {
      expect(
        screen.getByText("Workspace already matches checkpoint target ref."),
      ).toBeInTheDocument();
    });
  });
});
