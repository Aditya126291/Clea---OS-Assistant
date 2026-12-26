import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { ThemeProvider } from "@/lib/theme";
import { flushCommandOutputQueue, useHarnessStore } from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type {
  HarnessAdapterInfo,
  HarnessProject,
  HarnessRunSummary,
  HarnessTimelineItem,
} from "@/protocol/types";
import { AgentCard } from "./AgentCard";
import {
  DEFAULT_COMMANDER_WIDTH,
  HarnessAppShell,
  RightPanelResizeHandle,
} from "./HarnessAppShell";
import { HarnessSidebar } from "./HarnessSidebar";
import { VoiceCommanderPanel } from "./VoiceCommanderPanel";

function makeRun(overrides: Partial<HarnessRunSummary> = {}): HarnessRunSummary {
  return {
    run_id: "run-1",
    title: "Auth Refactor",
    status: "running",
    adapter: "claude_code",
    cli_session_id: "cli-sess-1",
    attachments: [],
    interaction_mode: "execute",
    permission_mode: "supervised",
    model_route: "auto",
    provider_route: "local",
    workspace_path: "/workspace/clea",
    branch_name: "feat/auth",
    goal: "Refactor OAuth refresh token flow",
    steps_taken: 2,
    max_steps: 12,
    goal_verified: null,
    verification_scope: "dispatch_only",
    input_tokens: 1800,
    output_tokens: 240,
    cloud_tokens: 0,
    latest_seq: 4,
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
    text: "Scanned 6 files",
    ...overrides,
  };
}

const SAMPLE_ADAPTERS: HarnessAdapterInfo[] = [
  {
    adapter: "clea_local",
    label: "Clea Local",
    command: "qwen3.5:4b",
    available: true,
    description: "Built-in local TaskPlanner",
  },
  {
    adapter: "claude_code",
    label: "Claude Code",
    command: "claude",
    available: true,
    version: "1.0.12",
    description: "Anthropic headless CLI",
  },
  {
    adapter: "codex",
    label: "Codex",
    command: "codex",
    available: true,
    version: "0.9.0",
    description: "OpenAI Codex CLI",
  },
  {
    adapter: "gemini_cli",
    label: "Gemini CLI",
    command: "gemini",
    available: false,
    description: "Google Gemini CLI",
  },
  {
    adapter: "opencode",
    label: "OpenCode",
    command: "opencode",
    available: false,
    description: "OpenCode CLI",
  },
];

const SAMPLE_PROJECTS: HarnessProject[] = [
  {
    project_id: "proj-1",
    name: "Clea",
    path: "/workspace/clea",
    last_opened_at: "2026-12-26T18:00:00Z",
    created_at: "2026-12-26T17:00:00Z",
  },
  {
    project_id: "proj-2",
    name: "Docs",
    path: "/workspace/docs",
    last_opened_at: "2026-12-26T17:30:00Z",
    created_at: "2026-12-26T16:00:00Z",
  },
];

describe("HarnessAppShell full-window 3-panel shell", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    useHarnessStore.getState().reset();
    useCleaStore.setState({
      connectionState: "connected",
      activeView: "chat",
      commandPaletteOpen: false,
      lastError: null,
      sessionId: "sess-1",
      messages: [],
      sending: false,
      conversations: [],
      selectedConversation: null,
      tasks: [],
      voiceState: "idle",
      callState: "idle",
      callOverlayOpen: false,
      voiceTranscripts: [],
      settings: {
        provider: "gemini",
        model: "gemini-3.8-flash",
        host: "127.0.0.1",
        port: 8765,
        approval_timeout_seconds: 120,
        tools: [
          {
            name: "harness_spawn_agent",
            description: "Spawn a headless CLI agent in Harness.",
            risk_level: "reversible",
          },
          {
            name: "harness_read_agent",
            description: "Read status and output from an agent.",
            risk_level: "read_only",
          },
        ],
        permission_tiers: [],
      },
    });
  });

  afterEach(() => {
    delete window.cleaDesktop;
    vi.restoreAllMocks();
  });

  it("completely unmounts standard Chat Sidebar & CallOverlay when switching to harness and restores cleanly on Back to Chat without reconnecting WS", () => {
    const connectSpy = vi.fn();
    const disconnectSpy = vi.fn();
    useCleaStore.setState({
      connect: connectSpy,
      disconnect: disconnectSpy,
      activeView: "chat",
      callOverlayOpen: true,
    });
    useHarnessStore.setState({
      shellLoaded: true,
      projects: SAMPLE_PROJECTS,
      adapters: SAMPLE_ADAPTERS,
      activeProjectPath: "/workspace/clea",
    });

    render(<App />);

    // Standard shell mounted in chat view (Sidebar + ChatView + CallOverlay)
    expect(connectSpy).toHaveBeenCalledTimes(1);
    expect(disconnectSpy).toHaveBeenCalledTimes(0);
    const chatSidebar = screen.getByLabelText("Sidebar");
    expect(chatSidebar).toBeInTheDocument();
    expect(within(chatSidebar).getByText("New chat")).toBeInTheDocument();
    expect(within(chatSidebar).getByText("History")).toBeInTheDocument();
    expect(screen.getByLabelText("Voice call overlay")).toBeInTheDocument();
    expect(screen.queryByTestId("harness-app-shell")).toBeNull();

    // Switch to harness -> standard Sidebar, Chat, & CallOverlay completely unmounted, 3-panel HarnessAppShell mounted
    act(() => {
      useCleaStore.getState().setActiveView("harness");
    });

    expect(screen.queryByLabelText("Sidebar")).toBeNull();
    expect(screen.queryByLabelText("Voice call overlay")).toBeNull();
    expect(screen.queryByText("New chat")).toBeNull();
    expect(screen.queryByText("History")).toBeNull();

    expect(screen.getByTestId("harness-app-shell")).toBeInTheDocument();
    const harnessSidebar = screen.getByTestId("harness-sidebar");
    expect(harnessSidebar).toBeInTheDocument();
    expect(screen.getByTestId("harness-view")).toBeInTheDocument();
    expect(screen.getByTestId("harness-commander-panel")).toBeInTheDocument();
    // Slide-over Inspector drawer is CLOSED by default
    expect(screen.queryByTestId("harness-inspector-panel")).toBeNull();

    // Live WebSocket stayed connected across the shell switch
    expect(connectSpy).toHaveBeenCalledTimes(1);
    expect(disconnectSpy).toHaveBeenCalledTimes(0);

    // Click Back to Chat in Panel 1 -> restores Standard Clea Shell without reconnecting
    fireEvent.click(within(harnessSidebar).getByText("Back to Chat"));
    expect(useCleaStore.getState().activeView).toBe("chat");
    expect(screen.queryByTestId("harness-app-shell")).toBeNull();
    const restoredSidebar = screen.getByLabelText("Sidebar");
    expect(restoredSidebar).toBeInTheDocument();
    expect(within(restoredSidebar).getByText("New chat")).toBeInTheDocument();
    expect(screen.getByLabelText("Voice call overlay")).toBeInTheDocument();
    expect(connectSpy).toHaveBeenCalledTimes(1);
    expect(disconnectSpy).toHaveBeenCalledTimes(0);
  }, 15_000);

  it("proves strict render isolation via Profiler: streaming item_delta & command_output into Card A does NOT re-render Card B, Panel 3, or Panel 1", () => {
    useHarnessStore.setState({
      shellLoaded: true,
      projects: SAMPLE_PROJECTS,
      adapters: SAMPLE_ADAPTERS,
      activeProjectPath: "/workspace/clea",
      runsById: {
        "run-a": makeRun({ run_id: "run-a", title: "Agent A", adapter: "claude_code" }),
        "run-b": makeRun({ run_id: "run-b", title: "Agent B", adapter: "codex" }),
      },
      runOrder: ["run-a", "run-b"],
      itemsById: {
        "item-a1": makeItem({
          item_id: "item-a1",
          kind: "reasoning",
          seq: 1,
          status: "running",
          text: "Initial A",
        }),
        "item-b1": makeItem({
          item_id: "item-b1",
          kind: "reasoning",
          seq: 1,
          status: "completed",
          text: "Stable B",
        }),
      },
      itemIdsByRun: {
        "run-a": ["item-a1"],
        "run-b": ["item-b1"],
      },
    });

    const renderCounts: Record<string, number> = {
      sidebar: 0,
      cardA: 0,
      cardB: 0,
      panel3: 0,
    };

    const onRender = (id: string) => {
      renderCounts[id] = (renderCounts[id] ?? 0) + 1;
    };

    const noopFocus = () => {};
    const noopInspect = () => {};

    render(
      <ThemeProvider>
        <div className="flex h-full w-full">
          <Profiler id="sidebar" onRender={onRender}>
            <HarnessSidebar />
          </Profiler>
          <Profiler id="cardA" onRender={onRender}>
            <AgentCard
              runId="run-a"
              isFocused={false}
              onToggleFocus={noopFocus}
              onInspect={noopInspect}
            />
          </Profiler>
          <Profiler id="cardB" onRender={onRender}>
            <AgentCard
              runId="run-b"
              isFocused={false}
              onToggleFocus={noopFocus}
              onInspect={noopInspect}
            />
          </Profiler>
          <Profiler id="panel3" onRender={onRender}>
            <VoiceCommanderPanel
              width={DEFAULT_COMMANDER_WIDTH}
              activeWorkspacePath="/workspace/clea"
              onFocusAgent={noopFocus}
            />
          </Profiler>
        </div>
      </ThemeProvider>,
    );

    const baseline = { ...renderCounts };
    expect(baseline.sidebar).toBe(1);
    expect(baseline.cardA).toBe(1);
    expect(baseline.cardB).toBe(1);
    expect(baseline.panel3).toBe(1);

    // Stream item_delta AND command_output bursts exclusively into Card A
    act(() => {
      for (let i = 1; i <= 5; i += 1) {
        useCleaStore.getState().applyEvent({
          frame_type: "event",
          event: "harness.item_delta",
          data: {
            run_id: "run-a",
            seq: 10 + i,
            item_id: "item-a1",
            field: "text",
            delta: ` delta-${i}`,
          },
        });
      }
      useCleaStore.getState().applyEvent({
        frame_type: "event",
        event: "harness.command_output",
        data: {
          run_id: "run-a",
          item_id: "cmd-a",
          stream: "stdout",
          chunk: "PASS card-a tests\n",
        },
      });
      flushCommandOutputQueue();
    });

    // Card A displays streamed delta AND live command output
    expect(screen.getByTestId("agent-card-run-a")).toHaveTextContent(
      "Initial A delta-1 delta-2 delta-3 delta-4 delta-5",
    );
    expect(screen.getByTestId("agent-card-command-output-run-a")).toHaveTextContent(
      "PASS card-a tests",
    );

    // Card B, Panel 3 (VoiceCommanderPanel), and Panel 1 (HarnessSidebar) had ZERO re-renders!
    expect(renderCounts.cardB).toBe(baseline.cardB);
    expect(renderCounts.panel3).toBe(baseline.panel3);
    expect(renderCounts.sidebar).toBe(baseline.sidebar);
  });

  it("opens Inspector as a slide-over drawer on demand, supports Panel 3 resizing, and toggles Grid/Focus + filters", () => {
    useHarnessStore.setState({
      shellLoaded: true,
      projects: SAMPLE_PROJECTS,
      adapters: SAMPLE_ADAPTERS,
      activeProjectPath: "/workspace/clea",
      runsById: {
        "run-1": makeRun({
          run_id: "run-1",
          title: "Claude Auth",
          adapter: "claude_code",
          status: "running",
        }),
        "run-2": makeRun({
          run_id: "run-2",
          title: "Codex Tests",
          adapter: "codex",
          status: "succeeded",
          goal_verified: true,
        }),
        "run-3": makeRun({
          run_id: "run-3",
          title: "Local Cleanup",
          adapter: "clea_local",
          status: "succeeded",
          goal_verified: true,
        }),
      },
      runOrder: ["run-1", "run-2", "run-3"],
      itemsById: {
        "it-1": makeItem({ item_id: "it-1", seq: 1, text: "Editing auth.ts" }),
      },
      itemIdsByRun: {
        "run-1": ["it-1"],
        "run-2": [],
        "run-3": [],
      },
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    // All 3 cards visible initially, Inspector closed by default
    expect(screen.getByTestId("agent-card-run-1")).toBeInTheDocument();
    expect(screen.getByTestId("agent-card-run-2")).toBeInTheDocument();
    expect(screen.getByTestId("agent-card-run-3")).toBeInTheDocument();
    expect(screen.queryByTestId("harness-inspector-panel")).toBeNull();

    // Filter by Active -> only run-1 visible
    fireEvent.click(screen.getByRole("tab", { name: /^Active/i }));
    expect(screen.getByTestId("agent-card-run-1")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-2")).toBeNull();
    expect(screen.queryByTestId("agent-card-run-3")).toBeNull();

    // Filter by Idle -> external CLI run-2 visible (ready for follow-up), local completed run-3 not
    fireEvent.click(screen.getByRole("tab", { name: /^Idle/i }));
    expect(screen.getByTestId("agent-card-run-2")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-1")).toBeNull();

    // Back to All, focus run-1 -> only run-1 rendered in single-agent focus mode
    fireEvent.click(screen.getByRole("tab", { name: /^All/i }));
    fireEvent.click(
      within(screen.getByTestId("agent-card-run-1")).getByRole("button", { name: /Focus agent/i }),
    );
    expect(screen.getByTestId("agent-card-run-1")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-2")).toBeNull();

    // Exit focus back to grid
    fireEvent.click(screen.getByRole("button", { name: /Grid view/i }));
    expect(screen.getByTestId("agent-card-run-2")).toBeInTheDocument();

    // Click Inspect on run-1 -> slide-over InspectorPanel opens
    fireEvent.click(
      within(screen.getByTestId("agent-card-run-1")).getByRole("button", {
        name: /Inspect agent/i,
      }),
    );
    expect(screen.getByTestId("harness-inspector-panel")).toBeInTheDocument();

    // Escape closes slide-over InspectorPanel cleanly
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("harness-inspector-panel")).toBeNull();

    // Resize handle adjusts Panel 3 width cleanly
    const commander = screen.getByTestId("harness-commander-panel");
    const handle = screen.getByTestId("right-panel-resize-handle");
    expect(commander.style.width).toBe(`${DEFAULT_COMMANDER_WIDTH}px`);
    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(commander.style.width).toBe(`${DEFAULT_COMMANDER_WIDTH + 24}px`);
    fireEvent.doubleClick(handle);
    expect(commander.style.width).toBe(`${DEFAULT_COMMANDER_WIDTH}px`);

    // Resize handle cleans up pointer listeners on unmount
    const onResize = vi.fn();
    const { unmount } = render(<RightPanelResizeHandle width={380} onResize={onResize} />);
    const handles = screen.getAllByTestId("right-panel-resize-handle");
    fireEvent.pointerDown(handles[handles.length - 1]!, { button: 0, clientX: 600 });
    unmount();
    window.dispatchEvent(new Event("pointermove"));
    expect(onResize).not.toHaveBeenCalled();
  });

  it("handles inline approvals, external CLI follow-up steering, NewAgentModal launch, projects CRUD, and sub-views", async () => {
    const approveSpy = vi.fn().mockResolvedValue(true);
    const steerSpy = vi.fn().mockResolvedValue(true);
    const createRunSpy = vi
      .fn()
      .mockResolvedValue(makeRun({ run_id: "run-new", title: "New CLI" }));
    const addProjectSpy = vi.fn().mockResolvedValue({
      project_id: "proj-3",
      name: "App",
      path: "/workspace/app",
    });
    const removeProjectSpy = vi.fn().mockResolvedValue(true);

    useHarnessStore.setState({
      shellLoaded: true,
      projects: SAMPLE_PROJECTS,
      adapters: SAMPLE_ADAPTERS,
      activeProjectPath: "/workspace/clea",
      runsById: {
        "run-cli-done": makeRun({
          run_id: "run-cli-done",
          title: "Claude Done",
          adapter: "claude_code",
          status: "succeeded",
        }),
        "run-local-done": makeRun({
          run_id: "run-local-done",
          title: "Local Done",
          adapter: "clea_local",
          status: "succeeded",
        }),
        "run-appr": makeRun({
          run_id: "run-appr",
          title: "Needs Approval",
          adapter: "clea_local",
          status: "awaiting_approval",
        }),
      },
      runOrder: ["run-appr", "run-cli-done", "run-local-done"],
      pendingApprovalsByRun: {
        "run-appr": [
          {
            approvalId: "appr-1",
            runId: "run-appr",
            itemId: "item-a",
            tool: "manage_file",
            arguments: { path: "app.ts" },
            riskLevel: "reversible",
            timeoutSeconds: 120,
            reason: "Write app.ts",
            status: "pending",
          },
        ],
      },
      approveRun: approveSpy,
      steerRun: steerSpy,
      createRun: createRunSpy,
      addProject: addProjectSpy,
      removeProject: removeProjectSpy,
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    // Inline approval inside AgentCard
    const apprBanner = screen.getByTestId("agent-card-approval-appr-1");
    fireEvent.click(within(apprBanner).getByRole("button", { name: /Allow workspace/i }));
    expect(approveSpy).toHaveBeenCalledWith("run-appr", "appr-1", "allow", "session_workspace");

    // Completed external CLI agent STILL accepts follow-up prompts
    const cliInput = screen.getByLabelText("Message Claude Done");
    expect(cliInput).not.toBeDisabled();
    fireEvent.change(cliInput, { target: { value: "Now add unit tests" } });
    await act(async () => {
      fireEvent.click(screen.getByLabelText("Send prompt to Claude Done"));
      await Promise.resolve();
    });
    expect(steerSpy).toHaveBeenCalledWith("run-cli-done", "Now add unit tests", undefined);

    // Completed clea_local agent disables follow-up input
    expect(screen.getByLabelText("Message Local Done")).toBeDisabled();

    // Open NewAgentModal and launch a Codex agent
    fireEvent.click(screen.getByRole("button", { name: /New Agent/i }));
    const modal = screen.getByTestId("new-agent-modal");
    fireEvent.click(within(modal).getByRole("radio", { name: /Codex/i }));
    fireEvent.change(within(modal).getByLabelText(/Agent Name/i), {
      target: { value: "Codex Auditor" },
    });
    fireEvent.change(within(modal).getByLabelText(/Initial Prompt/i), {
      target: { value: "Audit build scripts" },
    });
    await act(async () => {
      fireEvent.click(within(modal).getByRole("button", { name: /Launch Agent/i }));
      await Promise.resolve();
    });
    expect(createRunSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        adapter: "codex",
        title: "Codex Auditor",
        goal: "Audit build scripts",
        workspace_path: "/workspace/clea",
      }),
    );

    // Panel 1 Projects: add via Electron pickFolder when available
    window.cleaDesktop = {
      isElectron: true,
      getConnection: async () => null,
      pickFolder: vi.fn().mockResolvedValue("/workspace/app"),
    };
    const sidebar = screen.getByTestId("harness-sidebar");
    await act(async () => {
      fireEvent.click(within(sidebar).getByRole("button", { name: /Add project/i }));
      await Promise.resolve();
    });
    expect(addProjectSpy).toHaveBeenCalledWith("/workspace/app");

    // Remove a project from sidebar
    fireEvent.click(within(sidebar).getByRole("button", { name: /Remove project Docs/i }));
    expect(removeProjectSpy).toHaveBeenCalledWith("proj-2");

    // Navigate across Harness sub-views
    fireEvent.click(within(sidebar).getByRole("button", { name: /^Projects$/i }));
    expect(screen.getByTestId("harness-subview-projects")).toBeInTheDocument();

    fireEvent.click(within(sidebar).getByRole("button", { name: /^Agents$/i }));
    expect(screen.getByTestId("harness-subview-agents")).toBeInTheDocument();
    expect(screen.getByText("CLI Runtimes")).toBeInTheDocument();

    fireEvent.click(within(sidebar).getByRole("button", { name: /^Workflows$/i }));
    expect(screen.getByTestId("harness-subview-workflows")).toBeInTheDocument();
    expect(screen.getByText("Repository Health Audit")).toBeInTheDocument();

    fireEvent.click(within(sidebar).getByRole("button", { name: /^Tools$/i }));
    expect(screen.getByTestId("harness-subview-tools")).toBeInTheDocument();
    expect(screen.getByText("harness_spawn_agent")).toBeInTheDocument();

    fireEvent.click(within(sidebar).getByRole("button", { name: /^Settings$/i }));
    expect(screen.getByTestId("harness-subview-settings")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText("Harness Defaults")).toBeInTheDocument();
    });
  });
});
