import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { Profiler, useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { ChatView } from "@/features/chat/ChatView";
import { CommandPalette } from "@/features/command-palette/CommandPalette";
import { Sidebar } from "@/features/sidebar/Sidebar";
import { ThemeProvider } from "@/lib/theme";
import { flushCommandOutputQueue, useHarnessStore } from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type { HarnessRunSummary, HarnessTimelineItem } from "@/protocol/types";
import { CommandOutputDrawer } from "./CommandOutputDrawer";
import { ExecutionTimeline } from "./ExecutionTimeline";
import { HarnessComposer } from "./HarnessComposer";
import { RightPanelResizeHandle } from "./HarnessView";
import { InspectorPanel, type InspectorTab } from "./InspectorPanel";
import { RunsSidebar } from "./RunsSidebar";
import { TimelineItemRow } from "./TimelineItemRow";

function makeRun(overrides: Partial<HarnessRunSummary> = {}): HarnessRunSummary {
  return {
    run_id: "run-1",
    title: "Automate release notes",
    status: "running",
    interaction_mode: "execute",
    permission_mode: "supervised",
    model_route: "auto",
    provider_route: "local",
    workspace_path: "/workspace/clea",
    branch_name: "feat/release",
    goal: "Draft release notes and verify browser preview",
    steps_taken: 3,
    max_steps: 12,
    goal_verified: null,
    verification_scope: "browser_dom",
    input_tokens: 3056,
    output_tokens: 412,
    cloud_tokens: 0,
    latest_seq: 6,
    ...overrides,
  };
}

function makeItem(overrides: Partial<HarnessTimelineItem> = {}): HarnessTimelineItem {
  return {
    item_id: "item-1",
    kind: "tool_call",
    seq: 1,
    status: "completed",
    title: "search_files",
    text: "Found 4 files",
    ...overrides,
  };
}

/** Composes the reusable cockpit primitives to preserve full PR4 coverage alongside HarnessAppShell. */
function CockpitPrimitivesHarness() {
  const activeRunId = useHarnessStore((s) => s.activeRunId);
  const openRun = useHarnessStore((s) => s.openRun);
  const setRunMode = useHarnessStore((s) => s.setRunMode);
  const startNewRunDraft = useHarnessStore((s) => s.startNewRunDraft);
  const selectItem = useHarnessStore((s) => s.selectItem);

  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("context");
  const [inspectorWidth, setInspectorWidth] = useState(340);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [focusedCommandItemId, setFocusedCommandItemId] = useState<string | null>(null);

  return (
    <div className="flex h-full w-full">
      <RunsSidebar
        onSelectRun={(id) => {
          setFocusedCommandItemId(null);
          void openRun(id);
        }}
        onNewRun={() => {
          setFocusedCommandItemId(null);
          startNewRunDraft();
        }}
      />
      <div className="flex min-w-0 flex-1 flex-col">
        <button type="button" onClick={() => setDrawerOpen((v) => !v)}>
          Output
        </button>
        <ExecutionTimeline
          onSelectItem={(id) => selectItem(id)}
          onApprovePlan={() => {
            if (activeRunId) void setRunMode(activeRunId, { interaction_mode: "execute" });
          }}
          onOpenCommandOutput={(itemId) => {
            setFocusedCommandItemId(itemId);
            setDrawerOpen(true);
          }}
          onInspectDiff={(itemId) => {
            selectItem(itemId);
            setInspectorTab("diff");
          }}
        />
        <CommandOutputDrawer
          open={drawerOpen}
          onToggle={() => setDrawerOpen((v) => !v)}
          focusedItemId={focusedCommandItemId}
        />
        <HarnessComposer />
      </div>
      <RightPanelResizeHandle
        width={inspectorWidth}
        onResize={setInspectorWidth}
        minWidth={260}
        maxWidth={560}
        defaultWidth={340}
      />
      <InspectorPanel
        activeTab={inspectorTab}
        onTabChange={setInspectorTab}
        width={inspectorWidth}
        onClose={() => {}}
      />
    </div>
  );
}

describe("HarnessView & Cockpit integration", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    useHarnessStore.getState().reset();
    useCleaStore.setState({
      connectionState: "connected",
      activeView: "chat",
      commandPaletteOpen: false,
      lastError: null,
      sessionId: "sess-chat-1",
      messages: [],
      sending: false,
      conversations: [],
      selectedConversation: null,
      tasks: [],
      voiceState: "idle",
      callOverlayOpen: false,
    });
  });

  it("keeps ChatView free of cockpit chrome and promotes chat goals to HarnessView", () => {
    useCleaStore.setState({
      connect: vi.fn(),
      disconnect: vi.fn(),
      messages: [
        {
          id: "m1",
          role: "user",
          content: "Open browser and test checkout flow",
          streaming: false,
          toolCalls: [],
          approvals: [],
        },
      ],
    });
    useHarnessStore.setState({ shellLoaded: true });

    render(<App />);

    // ChatView has zero cockpit chrome
    expect(screen.getByLabelText("Chat")).toBeInTheDocument();
    expect(screen.queryByTestId("harness-view")).toBeNull();
    expect(screen.queryByTestId("harness-app-shell")).toBeNull();
    expect(screen.queryByTestId("harness-inspector-panel")).toBeNull();

    // Unobtrusive "Promote to Harness" pre-fills goal and switches to HarnessAppShell
    fireEvent.click(screen.getByRole("button", { name: /Promote to Harness/i }));
    expect(useCleaStore.getState().activeView).toBe("harness");
    expect(useHarnessStore.getState().draft.goal).toBe("Open browser and test checkout flow");
    expect(useHarnessStore.getState().draft.sourceChatSessionId).toBe("sess-chat-1");
    expect(screen.getByTestId("harness-app-shell")).toBeInTheDocument();
    expect(screen.getByTestId("harness-view")).toBeInTheDocument();
    expect(screen.getByTestId("harness-promoted-draft-bar")).toHaveTextContent(
      "Open browser and test checkout flow",
    );
    expect(screen.queryByLabelText("Chat")).toBeNull();
    expect(screen.queryByLabelText("Sidebar")).toBeNull();
  });

  it("navigates to Harness Cockpit via Sidebar and Ctrl+K CommandPalette", () => {
    render(
      <ThemeProvider>
        <Sidebar />
        <CommandPalette />
      </ThemeProvider>,
    );

    const nav = screen.getByRole("navigation", { name: "Main sections" });
    fireEvent.click(within(nav).getByRole("button", { name: /^Harness$/i }));
    expect(useCleaStore.getState().activeView).toBe("harness");

    fireEvent.click(within(nav).getByRole("button", { name: /^Chat$/i }));
    expect(useCleaStore.getState().activeView).toBe("chat");

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(screen.getByText("Open Harness Cockpit")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Open Harness Cockpit"));
    expect(useCleaStore.getState().activeView).toBe("harness");
  });

  it("renders sidebar runs, typed timeline items, inspector tabs, command output drawer, and upward history pagination", () => {
    const loadOlderSpy = vi.fn().mockResolvedValue(undefined);
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-1",
      runsById: {
        "run-1": makeRun(),
        "run-2": makeRun({
          run_id: "run-2",
          title: "Previous verified run",
          status: "succeeded",
          goal_verified: true,
          steps_taken: 4,
          branch_name: "main",
        }),
      },
      runOrder: ["run-1", "run-2"],
      itemsById: {
        "it-goal": makeItem({
          item_id: "it-goal",
          kind: "user_goal",
          seq: 1,
          text: "Draft release notes",
        }),
        "it-browser": makeItem({
          item_id: "it-browser",
          kind: "browser_action",
          seq: 2,
          title: "open_url",
          tier: "mv3_extension",
          arguments: { ref: "b12", url: "https://example.com" },
          goal_verified: true,
        }),
        "it-diff": makeItem({
          item_id: "it-diff",
          kind: "file_diff",
          seq: 3,
          title: "manage_file",
          arguments: { path: "CHANGELOG.md" },
          result: { diff: "+Added Harness Cockpit\n-Old placeholder" },
        }),
        "it-cmd": makeItem({
          item_id: "it-cmd",
          kind: "command",
          seq: 4,
          title: "pnpm test",
          text: "Running unit tests",
        }),
        "it-verify": makeItem({
          item_id: "it-verify",
          kind: "verification",
          seq: 5,
          title: "DOM verification",
          goal_verified: false,
          verification_scope: "browser_dom",
          text: "Target heading did not update.",
        }),
      },
      itemIdsByRun: {
        "run-1": ["it-goal", "it-browser", "it-diff", "it-cmd", "it-verify"],
      },
      hasOlderByRun: { "run-1": true },
      nextBeforeSeqByRun: { "run-1": 1 },
      historyStatusByRun: { "run-1": "idle" },
      tokenBudgetByRun: {
        "run-1": {
          input_tokens: 3056,
          output_tokens: 412,
          cloud_tokens: 0,
          local_ceiling_tokens: 12288,
          local_context_window: 16384,
        },
      },
      artifactsByRun: {
        "run-1": {
          latest_ui_snapshot: {
            window_title: "Clea Preview",
            transport: "mv3_extension",
            element_count: 1,
            elements: [{ ref: "b12", role: "button", name: "Publish" }],
          },
        },
      },
      loadOlderHistory: loadOlderSpy,
    });

    render(<CockpitPrimitivesHarness />);

    // Sidebar displays active & recent runs with branch badge, steps, and verification icon
    const sidebar = screen.getByTestId("harness-runs-sidebar");
    expect(within(sidebar).getByText("Automate release notes")).toBeInTheDocument();
    expect(within(sidebar).getByText("feat/release")).toBeInTheDocument();
    expect(within(sidebar).getByText("3/12 steps")).toBeInTheDocument();
    expect(within(sidebar).getByText("Previous verified run")).toBeInTheDocument();
    expect(within(sidebar).getByLabelText("Goal verified")).toBeInTheDocument();

    // Timeline renders typed items and triggers upward cursor pagination
    expect(screen.getByTestId("timeline-item-it-goal")).toBeInTheDocument();
    expect(screen.getByTestId("timeline-item-it-browser")).toBeInTheDocument();
    expect(screen.getByTestId("timeline-item-it-verify")).toHaveTextContent("Unverified");

    fireEvent.click(screen.getByRole("button", { name: /Load earlier steps/i }));
    expect(loadOlderSpy).toHaveBeenCalledWith("run-1");

    // Inspector defaults to Context showing qwen3.5:4b 16K utilization and $0 Local badge
    expect(screen.getByText(/qwen3\.5:4b · 16K Context/i)).toBeInTheDocument();
    expect(screen.getByText("$0 Local")).toBeInTheDocument();

    // Switch to Screen / Refs tab and filter refs
    const inspector = screen.getByTestId("harness-inspector-panel");
    fireEvent.click(within(inspector).getByRole("tab", { name: /Screen \/ Refs/i }));
    expect(within(inspector).getByText("Clea Preview")).toBeInTheDocument();
    expect(within(inspector).getByText("b12")).toBeInTheDocument();
    expect(within(inspector).getByText("Publish")).toBeInTheDocument();

    // Switch to Diff tab and verify diff lines render
    fireEvent.click(within(inspector).getByRole("tab", { name: /^Diff$/i }));
    expect(within(inspector).getByText("CHANGELOG.md")).toBeInTheDocument();
    expect(within(inspector).getByText("+Added Harness Cockpit")).toBeInTheDocument();

    // Resize handle adjusts inspector panel width via keyboard
    const handle = screen.getByTestId("right-panel-resize-handle");
    expect(inspector.style.width).toBe("340px");
    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(inspector.style.width).toBe("364px");

    // Ephemeral command output drawer displays rAF-flushed chunks
    act(() => {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.command_output",
        data: { run_id: "run-1", item_id: "it-cmd", stream: "stdout", chunk: "PASS 12 tests\n" },
      });
      flushCommandOutputQueue();
    });
    fireEvent.click(screen.getAllByRole("button", { name: /^Output$/i })[0]!);
    expect(screen.getByTestId("harness-command-output-body")).toHaveTextContent("PASS 12 tests");
  });

  it("supports Plan|Execute, permission/route controls on active runs and disables them on terminal runs", () => {
    const setRunModeSpy = vi.fn().mockResolvedValue(true);
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-active",
      runsById: {
        "run-active": makeRun({
          run_id: "run-active",
          status: "running",
          interaction_mode: "execute",
          permission_mode: "supervised",
          model_route: "auto",
        }),
        "run-terminal": makeRun({
          run_id: "run-terminal",
          status: "succeeded",
          goal_verified: true,
        }),
      },
      runOrder: ["run-active", "run-terminal"],
      setRunMode: setRunModeSpy,
    });

    render(<HarnessComposer />);

    const planBtn = screen.getByRole("button", { name: /^Plan$/i });
    const permSelect = screen.getByLabelText("Permission mode");
    const routeSelect = screen.getByLabelText("Model route");

    expect(planBtn).not.toBeDisabled();
    expect(permSelect).not.toBeDisabled();
    expect(routeSelect).not.toBeDisabled();

    fireEvent.click(planBtn);
    expect(setRunModeSpy).toHaveBeenCalledWith("run-active", { interaction_mode: "plan" });

    fireEvent.change(permSelect, { target: { value: "auto_workspace_edits" } });
    expect(setRunModeSpy).toHaveBeenCalledWith("run-active", {
      permission_mode: "auto_workspace_edits",
    });

    fireEvent.change(routeSelect, { target: { value: "local_only" } });
    expect(setRunModeSpy).toHaveBeenCalledWith("run-active", { model_route: "local_only" });

    // Switch to terminal run -> all harness.run_set_mode controls MUST be disabled
    setRunModeSpy.mockClear();
    act(() => {
      useHarnessStore.setState({ activeRunId: "run-terminal" });
    });

    expect(screen.getByRole("button", { name: /^Plan$/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /^Execute$/i })).toBeDisabled();
    expect(screen.getByLabelText("Permission mode")).toBeDisabled();
    expect(screen.getByLabelText("Model route")).toBeDisabled();
    expect(screen.getByText(/mode controls locked/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Plan$/i }));
    expect(setRunModeSpy).not.toHaveBeenCalled();
  });

  it("enforces two-click destructive approval confirmation and supports mid-flight steering", async () => {
    const approveSpy = vi.fn().mockResolvedValue(true);
    const steerSpy = vi.fn().mockResolvedValue(true);
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-1",
      runsById: {
        "run-1": makeRun({ run_id: "run-1", status: "awaiting_approval" }),
      },
      runOrder: ["run-1"],
      pendingApprovalsByRun: {
        "run-1": [
          {
            approvalId: "appr-dest",
            runId: "run-1",
            itemId: "item-9",
            tool: "manage_file",
            arguments: { action: "delete", path: "legacy.log" },
            riskLevel: "destructive",
            timeoutSeconds: 90,
            reason: "Destructive file deletion requires confirmation.",
            status: "pending",
          },
        ],
      },
      approveRun: approveSpy,
      steerRun: steerSpy,
    });

    render(<HarnessComposer />);

    const banner = screen.getByTestId("harness-approval-banner-appr-dest");
    expect(within(banner).getByText("destructive")).toBeInTheDocument();

    // First click MUST NOT approve yet; opens confirmation step
    fireEvent.click(within(banner).getByRole("button", { name: /^Allow$/i }));
    expect(approveSpy).not.toHaveBeenCalled();
    expect(
      within(banner).getByText(/Destructive action: click again to confirm execution/i),
    ).toBeInTheDocument();

    // Cancel returns cleanly without dispatching
    fireEvent.click(within(banner).getByRole("button", { name: /^Cancel$/i }));
    expect(approveSpy).not.toHaveBeenCalled();

    // Two-click confirmation dispatches allow
    fireEvent.click(within(banner).getByRole("button", { name: /^Allow$/i }));
    fireEvent.click(within(banner).getByRole("button", { name: /Confirm Destructive Action/i }));
    expect(approveSpy).toHaveBeenCalledWith("run-1", "appr-dest", "allow", "once");

    // Mid-flight steering submits instruction cleanly
    const steerBox = screen.getByLabelText("Steer active run");
    fireEvent.change(steerBox, { target: { value: "Skip screenshots and verify title only" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Send steering instruction/i }));
      await Promise.resolve();
    });
    expect(steerSpy).toHaveBeenCalledWith("run-1", "Skip screenshots and verify title only");
  });

  it("renders awaiting_plan approval action, uia_action, visual_ground, compaction, approval, summary, and history error retry", () => {
    const setRunModeSpy = vi.fn().mockResolvedValue(true);
    const loadOlderSpy = vi.fn().mockResolvedValue(undefined);
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-plan",
      runsById: {
        "run-plan": makeRun({
          run_id: "run-plan",
          status: "awaiting_plan",
          interaction_mode: "plan",
        }),
      },
      runOrder: ["run-plan"],
      itemsById: {
        "it-plan": makeItem({
          item_id: "it-plan",
          kind: "plan",
          seq: 1,
          title: "Proposed Execution Plan",
          text: "1. Focus window\n2. Click Publish",
        }),
        "it-uia": makeItem({
          item_id: "it-uia",
          kind: "uia_action",
          seq: 2,
          title: "ui_act",
          arguments: { ref: "e4" },
          goal_verified: true,
        }),
        "it-vis": makeItem({
          item_id: "it-vis",
          kind: "visual_ground",
          seq: 3,
          title: "locate_visual_target",
          tier: "v1",
        }),
        "it-appr": makeItem({
          item_id: "it-appr",
          kind: "approval",
          seq: 4,
          title: "manage_file",
          risk_level: "reversible",
          decision: "allow",
          scope: "once",
        }),
        "it-compact": makeItem({
          item_id: "it-compact",
          kind: "compaction",
          seq: 5,
          title: "Folded 3 earlier steps",
          text: "Summary of compacted steps",
        }),
        "it-sum": makeItem({
          item_id: "it-sum",
          kind: "summary",
          seq: 6,
          title: "Run Summary",
          goal_verified: true,
          text: "All steps verified.",
        }),
      },
      itemIdsByRun: {
        "run-plan": ["it-plan", "it-uia", "it-vis", "it-appr", "it-compact", "it-sum"],
      },
      hasOlderByRun: { "run-plan": true },
      nextBeforeSeqByRun: { "run-plan": 1 },
      historyStatusByRun: { "run-plan": "error" },
      historyErrorByRun: { "run-plan": "Cursor fetch failed" },
      setRunMode: setRunModeSpy,
      loadOlderHistory: loadOlderSpy,
    });

    render(<CockpitPrimitivesHarness />);

    expect(screen.getByText("Cursor fetch failed")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Retry$/i }));
    expect(loadOlderSpy).toHaveBeenCalledWith("run-plan");

    fireEvent.click(screen.getByRole("button", { name: /Approve & Execute/i }));
    expect(setRunModeSpy).toHaveBeenCalledWith("run-plan", { interaction_mode: "execute" });

    expect(screen.getByTestId("timeline-item-it-uia")).toHaveTextContent("e4");
    expect(screen.getByTestId("timeline-item-it-vis")).toHaveTextContent("v1");
    expect(screen.getByTestId("timeline-item-it-appr")).toHaveTextContent("allow · once");
    expect(screen.getByTestId("timeline-item-it-compact")).toHaveTextContent(
      "Folded 3 earlier steps",
    );
    expect(screen.getByTestId("timeline-item-it-sum")).toHaveTextContent("All steps verified.");
  });

  it("extracts visual grounding v# refs in Inspector and isolates CommandOutputDrawer buffers across runs", () => {
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-1",
      runsById: {
        "run-1": makeRun({ run_id: "run-1", title: "Run One" }),
        "run-2": makeRun({ run_id: "run-2", title: "Run Two" }),
      },
      runOrder: ["run-1", "run-2"],
      itemsById: {
        "it-vis": makeItem({
          item_id: "it-vis",
          kind: "visual_ground",
          seq: 1,
          title: "locate_visual_target",
          result: { ref: "v3", matched_label: "Play button", role: "button" },
        }),
        "it-cmd-1": makeItem({
          item_id: "it-cmd-1",
          kind: "command",
          seq: 2,
          title: "pytest",
        }),
      },
      itemIdsByRun: {
        "run-1": ["it-vis", "it-cmd-1"],
        "run-2": [],
      },
    });

    act(() => {
      useHarnessStore.getState().applyHarnessEvent({
        frame_type: "event",
        event: "harness.command_output",
        data: { run_id: "run-1", item_id: "it-cmd-1", stream: "stdout", chunk: "run-1 output\n" },
      });
      flushCommandOutputQueue();
    });

    render(<CockpitPrimitivesHarness />);

    const inspector = screen.getByTestId("harness-inspector-panel");
    fireEvent.click(within(inspector).getByRole("tab", { name: /Screen \/ Refs/i }));
    expect(within(inspector).getByText("v3")).toBeInTheDocument();
    expect(within(inspector).getByText("Play button")).toBeInTheDocument();

    // Open command output for run-1, then switch activeRunId to run-2 -> run-1 output must NOT leak
    fireEvent.click(screen.getAllByRole("button", { name: /^Output$/i })[0]!);
    expect(screen.getByTestId("harness-command-output-body")).toHaveTextContent("run-1 output");

    act(() => {
      useHarnessStore.setState({ activeRunId: "run-2" });
    });
    expect(screen.getByTestId("harness-command-output-body")).toHaveTextContent(
      "No live command output for this run.",
    );
  });

  it("prefers newest snapshot refs in Inspector, displays v# badges & persisted command tails, isolates per-run steer drafts, and cleans up resize listeners on unmount", () => {
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-1",
      runsById: {
        "run-1": makeRun({ run_id: "run-1", title: "Run One", status: "running" }),
        "run-2": makeRun({ run_id: "run-2", title: "Run Two", status: "running" }),
      },
      runOrder: ["run-1", "run-2"],
      itemsById: {
        "it-snap-old": makeItem({
          item_id: "it-snap-old",
          kind: "uia_action",
          seq: 1,
          tool: "ui_snapshot",
          title: "ui_snapshot",
          result: {
            window_title: "Old Login",
            transport: "mv3_extension",
            elements: [{ ref: "b1", role: "button", name: "Sign In" }],
          },
        }),
        "it-snap-new": makeItem({
          item_id: "it-snap-new",
          kind: "uia_action",
          seq: 2,
          tool: "ui_snapshot",
          title: "ui_snapshot",
          result: {
            window_title: "Current Dashboard",
            transport: "mv3_extension",
            elements: [{ ref: "b1", role: "button", name: "Publish Release" }],
          },
        }),
        "it-vis": makeItem({
          item_id: "it-vis",
          kind: "visual_ground",
          seq: 3,
          title: "locate_visual_target",
          result: { ref: "v3", matched_label: "Play button", role: "button" },
        }),
        "it-diff": makeItem({
          item_id: "it-diff",
          kind: "file_diff",
          seq: 4,
          title: "manage_file",
          arguments: { path: "README.md" },
          result: { diff: "+Updated docs" },
        }),
        "it-cmd-finished": makeItem({
          item_id: "it-cmd-finished",
          kind: "command",
          seq: 5,
          status: "completed",
          title: "pytest -q",
          text: "106 passed in 2.4s",
          result: { exit_code: 0, truncated: false },
        }),
      },
      itemIdsByRun: {
        "run-1": ["it-snap-old", "it-snap-new", "it-vis", "it-diff", "it-cmd-finished"],
        "run-2": [],
      },
    });

    render(<CockpitPrimitivesHarness />);

    // Visual ground row renders v3 ref badge directly from item.result.ref
    expect(screen.getByTestId("timeline-item-it-vis")).toHaveTextContent("v3");

    // Inspector Screen / Refs displays the LATEST snapshot's window_title & b1 ref (not stale Sign In)
    const inspector = screen.getByTestId("harness-inspector-panel");
    fireEvent.click(within(inspector).getByRole("tab", { name: /Screen \/ Refs/i }));
    expect(within(inspector).getByText("Current Dashboard")).toBeInTheDocument();
    expect(within(inspector).getByText("Publish Release")).toBeInTheDocument();
    expect(within(inspector).queryByText("Sign In")).toBeNull();

    // Clicking Diff button on file_diff row opens Diff tab and marks that entry selected
    fireEvent.click(
      within(screen.getByTestId("timeline-item-it-diff")).getByRole("button", { name: /^Diff$/i }),
    );
    expect(inspector.querySelector('[data-selected="true"]')).toHaveTextContent("README.md");

    // Clicking Output on a completed command item shows its persisted tail
    fireEvent.click(
      within(screen.getByTestId("timeline-item-it-cmd-finished")).getByRole("button", {
        name: /^Output$/i,
      }),
    );
    expect(screen.getByTestId("harness-command-output-body")).toHaveTextContent(
      "106 passed in 2.4s",
    );

    // Unsubmitted steer input stays isolated per run (does NOT leak from run-1 to run-2)
    const steerBox = screen.getByLabelText("Steer active run") as HTMLTextAreaElement;
    fireEvent.change(steerBox, { target: { value: "Only for run 1" } });
    expect(steerBox.value).toBe("Only for run 1");

    act(() => {
      useHarnessStore.setState({ activeRunId: "run-2" });
    });
    expect((screen.getByLabelText("Steer active run") as HTMLTextAreaElement).value).toBe("");

    act(() => {
      useHarnessStore.setState({ activeRunId: "run-1" });
    });
    expect((screen.getByLabelText("Steer active run") as HTMLTextAreaElement).value).toBe(
      "Only for run 1",
    );

    // RightPanelResizeHandle cleans up window pointer listeners on unmount mid-drag
    const onResize = vi.fn();
    const { unmount } = render(<RightPanelResizeHandle width={340} onResize={onResize} />);
    const resizeHandles = screen.getAllByTestId("right-panel-resize-handle");
    const standaloneHandle = resizeHandles[resizeHandles.length - 1]!;
    fireEvent.pointerDown(standaloneHandle, { button: 0, clientX: 500 });
    unmount();
    window.dispatchEvent(new Event("pointermove"));
    expect(onResize).not.toHaveBeenCalled();
  });

  it("proves render isolation: streaming harness.item_delta into item N does NOT re-render ChatView, RunsSidebar, HarnessComposer, or sibling TimelineItemRows", () => {
    useHarnessStore.setState({
      shellLoaded: true,
      activeRunId: "run-iso",
      runsById: { "run-iso": makeRun({ run_id: "run-iso" }) },
      runOrder: ["run-iso"],
      itemsById: {
        "item-1": makeItem({ item_id: "item-1", seq: 1, kind: "user_goal", text: "Goal" }),
        "item-2": makeItem({
          item_id: "item-2",
          seq: 2,
          kind: "reasoning",
          status: "running",
          text: "Start",
        }),
        "item-3": makeItem({ item_id: "item-3", seq: 3, kind: "tool_call", text: "Done" }),
      },
      itemIdsByRun: { "run-iso": ["item-1", "item-2", "item-3"] },
    });

    const renderCounts: Record<string, number> = {
      chat: 0,
      sidebar: 0,
      composer: 0,
      "item-1": 0,
      "item-2": 0,
      "item-3": 0,
    };

    const onRender = (id: string) => {
      renderCounts[id] = (renderCounts[id] ?? 0) + 1;
    };

    const noop = () => {};

    render(
      <ThemeProvider>
        <div>
          <Profiler id="chat" onRender={onRender}>
            <ChatView />
          </Profiler>
          <Profiler id="sidebar" onRender={onRender}>
            <RunsSidebar onSelectRun={noop} onNewRun={noop} />
          </Profiler>
          <Profiler id="composer" onRender={onRender}>
            <HarnessComposer />
          </Profiler>
          <Profiler id="item-1" onRender={onRender}>
            <TimelineItemRow itemId="item-1" />
          </Profiler>
          <Profiler id="item-2" onRender={onRender}>
            <TimelineItemRow itemId="item-2" />
          </Profiler>
          <Profiler id="item-3" onRender={onRender}>
            <TimelineItemRow itemId="item-3" />
          </Profiler>
        </div>
      </ThemeProvider>,
    );

    const baseline = { ...renderCounts };
    expect(baseline.chat).toBeGreaterThanOrEqual(1);
    expect(baseline.sidebar).toBe(1);
    expect(baseline.composer).toBe(1);
    expect(baseline["item-1"]).toBe(1);
    expect(baseline["item-2"]).toBe(1);
    expect(baseline["item-3"]).toBe(1);

    // Stream 4 deltas into item-2 through the CleaStore -> HarnessStore event bridge
    act(() => {
      for (let i = 1; i <= 4; i += 1) {
        useCleaStore.getState().applyEvent({
          frame_type: "event",
          event: "harness.item_delta",
          data: {
            run_id: "run-iso",
            seq: 10 + i,
            item_id: "item-2",
            field: "text",
            delta: ` chunk-${i}`,
          },
        });
      }
    });

    // item-2 updated and re-rendered
    expect(screen.getByTestId("timeline-item-item-2")).toHaveTextContent(
      "Start chunk-1 chunk-2 chunk-3 chunk-4",
    );
    expect(renderCounts["item-2"]).toBeGreaterThan(baseline["item-2"]);

    // Sibling rows, HarnessComposer, RunsSidebar, and ChatView experienced ZERO re-renders
    expect(renderCounts["item-1"]).toBe(baseline["item-1"]);
    expect(renderCounts["item-3"]).toBe(baseline["item-3"]);
    expect(renderCounts.composer).toBe(baseline.composer);
    expect(renderCounts.sidebar).toBe(baseline.sidebar);
    expect(renderCounts.chat).toBe(baseline.chat);
  });
});
