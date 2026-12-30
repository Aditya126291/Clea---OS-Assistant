import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { ThemeProvider } from "@/lib/theme";
import {
  canSteerHarnessRun,
  flushCommandOutputQueue,
  isTerminalHarnessStatus,
  useHarnessStore,
} from "@/protocol/harnessStore";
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

    // Click Chat in the shared mode switcher in Panel 1 -> restores Standard Clea Shell without reconnecting
    fireEvent.click(within(harnessSidebar).getByRole("button", { name: /^Chat$/i }));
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
    fireEvent.click(screen.getAllByRole("button", { name: /New task/i })[0]!);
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

  it("shows Antigravity and Antigravity (SSH) in NewAgentModal and submits ssh:// workspace_path, ssh_host, and remote_path", async () => {
    const createRunSpy = vi
      .fn()
      .mockResolvedValue(
        makeRun({ run_id: "run-ssh", title: "Remote Agent", adapter: "antigravity_ssh" }),
      );
    const adaptersWithSsh: HarnessAdapterInfo[] = [
      {
        adapter: "clea_local",
        label: "Clea Local",
        command: "qwen3.5:4b",
        available: true,
        description: "Built-in local TaskPlanner",
      },
      {
        adapter: "antigravity",
        label: "Antigravity",
        command: "agy",
        available: true,
        description: "Google Antigravity headless CLI",
      },
      {
        adapter: "antigravity_ssh",
        label: "Antigravity (SSH)",
        command: "ssh",
        available: true,
        description: "Google Antigravity over OpenSSH",
        ssh_hosts: [
          { alias: "devbox", hostname: "10.0.0.10", user: "dev", port: 22 },
          { alias: "gpu-node", hostname: "10.0.0.20", user: "runner" },
        ],
      },
    ];

    useHarnessStore.setState({
      shellLoaded: true,
      projects: SAMPLE_PROJECTS,
      adapters: adaptersWithSsh,
      activeProjectPath: "/workspace/clea",
      createRun: createRunSpy,
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    fireEvent.click(screen.getAllByRole("button", { name: /New task/i })[0]!);
    const modal = screen.getByTestId("new-agent-modal");
    expect(within(modal).getByRole("radio", { name: /^Antigravity\b/i })).toBeInTheDocument();
    const sshRadio = within(modal).getByRole("radio", { name: /Antigravity \(SSH\)/i });
    expect(sshRadio).toBeInTheDocument();

    fireEvent.click(sshRadio);
    const hostSelect = within(modal).getByLabelText("SSH host");
    expect(hostSelect).toHaveValue("devbox");
    fireEvent.change(hostSelect, { target: { value: "gpu-node" } });
    fireEvent.change(within(modal).getByLabelText("Remote workspace path"), {
      target: { value: "/home/runner/repo" },
    });
    fireEvent.change(within(modal).getByLabelText(/Initial Prompt/i), {
      target: { value: "Run remote benchmarks" },
    });

    await act(async () => {
      fireEvent.click(within(modal).getByRole("button", { name: /Launch Agent/i }));
      await Promise.resolve();
    });

    expect(createRunSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        adapter: "antigravity_ssh",
        goal: "Run remote benchmarks",
        workspace_path: "ssh://gpu-node/home/runner/repo",
        ssh_host: "gpu-node",
        remote_path: "/home/runner/repo",
      }),
    );
    expect(createRunSpy.mock.calls[0]?.[0]?.max_steps).toBeUndefined();
  });

  it("sends source harness_commander when submitting from VoiceCommanderPanel", async () => {
    const sendMessageSpy = vi.fn().mockResolvedValue(undefined);
    useCleaStore.setState({ sendMessage: sendMessageSpy });

    render(
      <ThemeProvider>
        <VoiceCommanderPanel
          width={DEFAULT_COMMANDER_WIDTH}
          activeWorkspacePath="/workspace/clea"
          onFocusAgent={() => {}}
        />
      </ThemeProvider>,
    );

    fireEvent.change(screen.getByLabelText("Ask Clea or command agents"), {
      target: { value: "Launch an audit agent" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Send command/i }));
      await Promise.resolve();
    });

    expect(sendMessageSpy).toHaveBeenCalledWith("Launch an audit agent", undefined, {
      preserveView: true,
      source: "harness_commander",
      activeWorkspacePath: "/workspace/clea",
    });
  });

  it("keeps paused clea_local runs steerable with Paused (step limit) label and prompt", () => {
    const pausedRun = makeRun({
      run_id: "run-paused",
      title: "Paused Local",
      adapter: "clea_local",
      status: "paused",
      steps_taken: 35,
      max_steps: 35,
    });
    expect(isTerminalHarnessStatus("paused")).toBe(false);
    expect(canSteerHarnessRun(pausedRun)).toBe(true);

    useHarnessStore.setState({
      shellLoaded: true,
      runsById: { "run-paused": pausedRun },
      runOrder: ["run-paused"],
    });

    render(
      <ThemeProvider>
        <AgentCard
          runId="run-paused"
          isFocused={false}
          onToggleFocus={() => {}}
          onInspect={() => {}}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("Paused (step limit)")).toBeInTheDocument();
    const input = screen.getByLabelText("Message Paused Local");
    expect(input).not.toBeDisabled();
    expect(input).toHaveAttribute("placeholder", "Step limit reached — message to continue…");
  });

  it("wires Refresh, Clear/Clear All, AgentCard Remove, and AgentsSubView Remove actions", async () => {
    const deleteRunSpy = vi.fn().mockResolvedValue(true);
    const clearRunsSpy = vi.fn().mockResolvedValue(1);
    const loadShellSnapshotSpy = vi.fn().mockResolvedValue(undefined);
    const loadAdaptersSpy = vi.fn().mockResolvedValue(undefined);

    useHarnessStore.setState({
      shellLoaded: true,
      shellLoading: false,
      projects: SAMPLE_PROJECTS,
      adapters: SAMPLE_ADAPTERS,
      activeProjectPath: "/workspace/clea",
      runsById: {
        "run-done": makeRun({
          run_id: "run-done",
          title: "Finished CLI",
          adapter: "claude_code",
          status: "succeeded",
        }),
        "run-live": makeRun({
          run_id: "run-live",
          title: "Active CLI",
          adapter: "codex",
          status: "running",
        }),
      },
      runOrder: ["run-done", "run-live"],
      deleteRun: deleteRunSpy,
      clearRuns: clearRunsSpy,
      loadShellSnapshot: loadShellSnapshotSpy,
      loadAdapters: loadAdaptersSpy,
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    // Refresh button reloads shell snapshot and adapters
    fireEvent.click(screen.getByTestId("harness-refresh-agents"));
    expect(loadShellSnapshotSpy).toHaveBeenCalledTimes(1);
    expect(loadAdaptersSpy).toHaveBeenCalledTimes(1);

    // Clear button clears finished runs when completed > 0
    const clearBtn = screen.getByTestId("harness-clear-agents");
    expect(clearBtn).toHaveAttribute("aria-label", "Clear finished agents");
    expect(clearBtn).toHaveTextContent("Clear");
    fireEvent.click(clearBtn);
    expect(clearRunsSpy).toHaveBeenCalledWith(false);

    // AgentCard Remove button calls deleteRun with exact runId and status-aware title
    const removeDoneBtn = screen.getByTestId("agent-card-remove-run-done");
    expect(removeDoneBtn).toHaveAttribute("title", "Remove agent");
    fireEvent.click(removeDoneBtn);
    expect(deleteRunSpy).toHaveBeenCalledWith("run-done");

    const removeLiveBtn = screen.getByTestId("agent-card-remove-run-live");
    expect(removeLiveBtn).toHaveAttribute("title", "Stop and remove agent");
    fireEvent.click(removeLiveBtn);
    expect(deleteRunSpy).toHaveBeenCalledWith("run-live");

    // When only active runs remain, Clear becomes Clear All and requires explicit confirmation
    act(() => {
      useHarnessStore.setState({
        runsById: {
          "run-live": makeRun({
            run_id: "run-live",
            title: "Active CLI",
            adapter: "codex",
            status: "running",
          }),
        },
        runOrder: ["run-live"],
      });
    });
    const clearAllBtn = screen.getByTestId("harness-clear-agents");
    expect(clearAllBtn).toHaveAttribute("aria-label", "Clear all agents");
    expect(clearAllBtn).toHaveTextContent("Clear All");
    fireEvent.click(clearAllBtn);
    // Guard blocks immediate destructive clear of active runs
    expect(clearRunsSpy).not.toHaveBeenCalledWith(true);
    expect(screen.getByTestId("harness-clear-all-confirm")).toBeInTheDocument();

    // Cancel dismisses the guard without terminating active runs
    fireEvent.click(screen.getByTestId("harness-clear-all-cancel-btn"));
    expect(screen.queryByTestId("harness-clear-all-confirm")).toBeNull();
    expect(clearRunsSpy).not.toHaveBeenCalledWith(true);

    // Re-open and confirm calls clearRuns(true)
    fireEvent.click(screen.getByTestId("harness-clear-agents"));
    fireEvent.click(screen.getByTestId("harness-clear-all-confirm-btn"));
    expect(clearRunsSpy).toHaveBeenCalledWith(true);

    // Agents sub-view Run History table Remove button calls deleteRun
    fireEvent.click(
      within(screen.getByTestId("harness-sidebar")).getByRole("button", { name: /^Agents$/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Remove Active CLI" }));
    expect(deleteRunSpy).toHaveBeenCalledWith("run-live");

    // When no runs exist, Clear button is hidden
    act(() => {
      useHarnessStore.setState({
        selectedNav: "workspace",
        runsById: {},
        runOrder: [],
      });
    });
    expect(screen.queryByTestId("harness-clear-agents")).toBeNull();
  });

  it("displays dynamic Inspector adapter/model labels and both last-hop and cumulative tokens", () => {
    useHarnessStore.setState({
      adapters: SAMPLE_ADAPTERS,
      runsById: {
        "run-agy": makeRun({
          run_id: "run-agy",
          title: "Local Antigravity",
          adapter: "antigravity",
          provider_route: "antigravity",
          active_model: null,
          status: "succeeded",
          input_tokens: 9400,
          output_tokens: 1200,
          last_hop_input_tokens: 3100,
          last_hop_output_tokens: 420,
          cloud_tokens: 0,
        }),
        "run-agy-model": makeRun({
          run_id: "run-agy-model",
          title: "Local Antigravity Custom Model",
          adapter: "antigravity",
          provider_route: "antigravity",
          active_model: "gemini-3.8-pro",
          status: "succeeded",
          input_tokens: 4000,
          output_tokens: 500,
          last_hop_input_tokens: 1500,
          last_hop_output_tokens: 200,
          cloud_tokens: 0,
        }),
        "run-cloud": makeRun({
          run_id: "run-cloud",
          title: "Cloud Fallback",
          adapter: "clea_local",
          provider_route: "cloud",
          active_model: "gemini-3.8-flash",
          status: "succeeded",
          input_tokens: 18000,
          output_tokens: 2400,
          last_hop_input_tokens: 6200,
          last_hop_output_tokens: 800,
          cloud_tokens: 20400,
        }),
        "run-local": makeRun({
          run_id: "run-local",
          title: "Local Qwen",
          adapter: "clea_local",
          provider_route: "local",
          active_model: "qwen3.5:4b",
          status: "succeeded",
          input_tokens: 12000,
          output_tokens: 900,
          last_hop_input_tokens: 4200,
          last_hop_output_tokens: 300,
          cloud_tokens: 0,
        }),
      },
      runOrder: ["run-agy", "run-agy-model", "run-cloud", "run-local"],
      activeRunId: "run-agy",
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    // Open Inspector drawer and switch to the Context tab
    fireEvent.click(screen.getByRole("button", { name: /Inspector/i }));
    const inspector = screen.getByTestId("harness-inspector-panel");
    fireEvent.click(within(inspector).getByRole("tab", { name: /^Context$/i }));

    // Antigravity run displays Antigravity (agy) instead of hardcoded qwen3.5:4b
    const labelEl = screen.getByTestId("inspector-runtime-label");
    expect(labelEl).toHaveTextContent(/Antigravity \(agy\)/i);
    expect(labelEl).not.toHaveTextContent(/qwen3\.5:4b/i);
    expect(screen.getByTestId("inspector-last-hop-tokens")).toHaveTextContent(/3\.1K in/i);
    expect(screen.getByTestId("inspector-last-hop-tokens")).toHaveTextContent(/420 out/i);
    expect(screen.getByTestId("inspector-cumulative-tokens")).toHaveTextContent(/10\.6K/i);

    // Custom active_model on Antigravity displays Antigravity (<model>)
    act(() => {
      useHarnessStore.setState({ activeRunId: "run-agy-model" });
    });
    expect(screen.getByTestId("inspector-runtime-label")).toHaveTextContent(
      /Antigravity \(gemini-3\.8-pro\)/i,
    );

    // Switch to Gemini Cloud run -> shows Gemini Cloud (gemini-3.8-flash)
    act(() => {
      useHarnessStore.setState({ activeRunId: "run-cloud" });
    });
    expect(screen.getByTestId("inspector-runtime-label")).toHaveTextContent(
      /Gemini Cloud \(gemini-3\.8-flash\)/i,
    );
    expect(screen.getByTestId("inspector-last-hop-tokens")).toHaveTextContent(/6\.2K in/i);
    expect(screen.getByTestId("inspector-cumulative-tokens")).toHaveTextContent(/20\.4K/i);

    // Switch to local clea_local run -> shows qwen3.5:4b · 16K Context + last-hop ceiling bar
    act(() => {
      useHarnessStore.setState({ activeRunId: "run-local" });
    });
    expect(screen.getByTestId("inspector-runtime-label")).toHaveTextContent(
      /qwen3\.5:4b · 16K Context/i,
    );
    expect(screen.getByTestId("inspector-last-hop-tokens")).toHaveTextContent(/4\.2K \/ 12\.3K/i);
    expect(screen.getByTestId("inspector-cumulative-tokens")).toHaveTextContent(/12\.9K/i);
  });

  it("shows explicit Cancelled badge and keeps Active/Idle/Completed/Cancelled counts mutually exclusive", () => {
    useHarnessStore.setState({
      adapters: SAMPLE_ADAPTERS,
      runsById: {
        "run-running": makeRun({
          run_id: "run-running",
          title: "Running Agent",
          adapter: "clea_local",
          status: "running",
        }),
        "run-paused": makeRun({
          run_id: "run-paused",
          title: "Paused Agent",
          adapter: "clea_local",
          status: "paused",
        }),
        "run-succeeded": makeRun({
          run_id: "run-succeeded",
          title: "Succeeded Local Agent",
          adapter: "clea_local",
          status: "succeeded",
        }),
        "run-failed": makeRun({
          run_id: "run-failed",
          title: "Failed Agent",
          adapter: "clea_local",
          status: "failed",
        }),
        "run-cancelled": makeRun({
          run_id: "run-cancelled",
          title: "Cancelled Agent",
          adapter: "claude_code",
          status: "cancelled",
        }),
      },
      runOrder: ["run-running", "run-paused", "run-succeeded", "run-failed", "run-cancelled"],
      activeRunId: "run-running",
      gridFilter: "all",
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    // Cancelled card displays explicit "Cancelled" badge and never "Idle"
    const cancelledBadge = screen.getByTestId("agent-card-status-run-cancelled");
    expect(cancelledBadge).toHaveTextContent(/^Cancelled$/);

    // Mutually exclusive counts: All=5, Active=1, Idle=1, Completed=2, Cancelled=1 (sum=5)
    const tablist = screen.getByRole("tablist", { name: "Filter agents by status" });
    const allTab = within(tablist).getByRole("tab", { name: /^All\s*5$/i });
    const activeTab = within(tablist).getByRole("tab", { name: /^Active\s*1$/i });
    const idleTab = within(tablist).getByRole("tab", { name: /^Idle\s*1$/i });
    const completedTab = within(tablist).getByRole("tab", { name: /^Completed\s*2$/i });
    const cancelledTab = within(tablist).getByRole("tab", { name: /^Cancelled\s*1$/i });
    expect(allTab).toBeInTheDocument();
    expect(activeTab).toBeInTheDocument();
    expect(idleTab).toBeInTheDocument();
    expect(completedTab).toBeInTheDocument();
    expect(cancelledTab).toBeInTheDocument();

    // Clicking Cancelled filter shows ONLY the cancelled agent
    fireEvent.click(cancelledTab);
    expect(screen.getByTestId("agent-card-run-cancelled")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-paused")).toBeNull();
    expect(screen.queryByTestId("agent-card-run-succeeded")).toBeNull();

    // Clicking Idle filter shows ONLY the paused agent (never cancelled)
    fireEvent.click(idleTab);
    expect(screen.getByTestId("agent-card-run-paused")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-cancelled")).toBeNull();

    // Clicking Completed filter shows succeeded + failed (never cancelled)
    fireEvent.click(completedTab);
    expect(screen.getByTestId("agent-card-run-succeeded")).toBeInTheDocument();
    expect(screen.getByTestId("agent-card-run-failed")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-card-run-cancelled")).toBeNull();
  });

  it("defaults NewAgentModal to antigravity when healthy and falls back to clea_local when unavailable", () => {
    const createRunSpy = vi.fn().mockResolvedValue(makeRun({ adapter: "antigravity" }));
    useHarnessStore.setState({
      adapters: [
        {
          adapter: "clea_local",
          label: "Clea Local",
          command: "qwen3.5:4b",
          available: true,
        },
        {
          adapter: "antigravity",
          label: "Antigravity",
          command: "agy",
          available: true,
        },
        {
          adapter: "antigravity_ssh",
          label: "Antigravity (SSH)",
          command: "ssh",
          available: true,
        },
      ],
      createRun: createRunSpy,
      draftAdapterExplicit: false,
    });

    const { unmount } = render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    fireEvent.click(screen.getAllByRole("button", { name: /New task/i })[0]);
    const radioGroup = screen.getByRole("radiogroup", { name: "Select CLI adapter" });
    const agyRadio = within(radioGroup).getByRole("radio", { name: /^Antigravity(?!\s*\(SSH\))/i });
    const localRadio = within(radioGroup).getByRole("radio", { name: /^Clea Local/i });
    expect(agyRadio).toHaveAttribute("aria-checked", "true");
    expect(localRadio).toHaveAttribute("aria-checked", "false");
    unmount();

    // When antigravity is unavailable (even if antigravity_ssh is available), fall back to clea_local
    useHarnessStore.setState({
      adapters: [
        {
          adapter: "clea_local",
          label: "Clea Local",
          command: "qwen3.5:4b",
          available: true,
        },
        {
          adapter: "antigravity",
          label: "Antigravity",
          command: "agy",
          available: false,
        },
        {
          adapter: "antigravity_ssh",
          label: "Antigravity (SSH)",
          command: "ssh",
          available: true,
        },
      ],
      draftAdapterExplicit: false,
    });

    render(
      <ThemeProvider>
        <HarnessAppShell />
      </ThemeProvider>,
    );

    fireEvent.click(screen.getAllByRole("button", { name: /New task/i })[0]);
    const radioGroup2 = screen.getByRole("radiogroup", { name: "Select CLI adapter" });
    expect(within(radioGroup2).getByRole("radio", { name: /^Clea Local/i })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      within(radioGroup2).getByRole("radio", { name: /^Antigravity \(SSH\)/i }),
    ).toHaveAttribute("aria-checked", "false");
  });
});
