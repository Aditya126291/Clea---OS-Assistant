import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { ActivityView } from "@/features/activity/ActivityView";
import { CommandPalette } from "@/features/command-palette/CommandPalette";
import { MemoryView } from "@/features/memory/MemoryView";
import { QuickAskWindow } from "@/features/quick-ask/QuickAskWindow";
import { SettingsView } from "@/features/settings/SettingsView";
import { Sidebar } from "@/features/sidebar/Sidebar";
import { ThemeProvider } from "@/lib/theme";
import { useCleaStore } from "@/protocol/store";

describe("UI screens & navigation", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    useCleaStore.setState({
      connectionState: "connected",
      activeView: "chat",
      commandPaletteOpen: false,
      lastError: null,
      sessionId: "sess-1234",
      messages: [],
      sending: false,
      conversations: [
        {
          date: "2026-11-12",
          session_id: "hist-1",
          title: "Morning check-in",
          turns: 2,
          last_time: "09:15:00",
        },
      ],
      selectedConversation: null,
      tasks: [
        {
          task_id: "t1",
          title: "Check weather",
          status: "running",
          started_at: "2026-11-12T09:00:00Z",
          finished_at: null,
          detail: null,
        },
        {
          task_id: "t2",
          title: "List files",
          status: "succeeded",
          started_at: "2026-11-12T08:50:00Z",
          finished_at: "2026-11-12T08:50:01Z",
          detail: null,
        },
      ],
      memoryLongTerm: "# Memory\n\n- Likes concise answers.",
      memoryDays: ["2026-11-12"],
      selectedMemoryDay: "2026-11-12",
      memoryDailyContent: "**User:** Hi\n\n**Clea:** Hello!",
      memoryLoading: false,
      settings: {
        provider: "gemini",
        model: "gemini-3.8-flash",
        host: "127.0.0.1",
        port: 8765,
        approval_timeout_seconds: 120,
        tools: [
          {
            name: "get_system_info",
            description: "Read local clock and platform.",
            risk_level: "read_only",
          },
        ],
        permission_tiers: [
          { tier: "read_only", policy: "auto_allow" },
          { tier: "reversible", policy: "ask" },
          { tier: "destructive", policy: "ask_confirm" },
        ],
      },
      settingsLoading: false,
      voiceState: "idle",
      callOverlayOpen: false,
    });
  });

  it("renders grouped conversations in Sidebar and navigates across views", () => {
    const openConv = vi.fn().mockResolvedValue(undefined);
    useCleaStore.setState({ openConversation: openConv });

    render(
      <ThemeProvider>
        <Sidebar />
      </ThemeProvider>,
    );

    expect(screen.getByText("2026-11-12")).toBeInTheDocument();
    expect(screen.getByText("Morning check-in")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Morning check-in"));
    expect(openConv).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /Activity/i }));
    expect(useCleaStore.getState().activeView).toBe("activity");

    fireEvent.click(screen.getByRole("button", { name: /Memory/i }));
    expect(useCleaStore.getState().activeView).toBe("memory");

    fireEvent.click(screen.getByRole("button", { name: /Settings/i }));
    expect(useCleaStore.getState().activeView).toBe("settings");

    const footer = screen.getByTestId("sidebar-footer");
    expect(within(footer).getByRole("button", { name: /^Voice$/i })).toBeInTheDocument();
    expect(within(footer).getByRole("button", { name: /Theme:/i })).toBeInTheDocument();
    expect(within(footer).queryByRole("button", { name: /^Log$/i })).toBeNull();
    expect(
      within(footer).queryByRole("button", { name: /Open Voice Companion Transcript/i }),
    ).toBeNull();
  });

  it("renders running and finished tasks in ActivityView", () => {
    render(<ActivityView />);
    expect(screen.getByText("Check weather")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
    expect(screen.getByText("List files")).toBeInTheDocument();
    expect(screen.getByText("succeeded")).toBeInTheDocument();
  });

  it("renders long-term memory and daily logs in MemoryView", () => {
    const loadMemory = vi.fn().mockResolvedValue(undefined);
    const loadDailyMemory = vi.fn().mockResolvedValue(undefined);
    useCleaStore.setState({ loadMemory, loadDailyMemory });

    render(<MemoryView />);
    expect(loadMemory).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/Likes concise answers/i)).toBeInTheDocument();
    expect(screen.getByText(/Hello!/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "2026-11-12" }));
    expect(loadDailyMemory).toHaveBeenCalledWith("2026-11-12");
  });

  it("renders non-secret provider, endpoint, and permission tiers in SettingsView", async () => {
    const loadSettings = vi.fn().mockResolvedValue(undefined);
    const getAutoLaunch = vi.fn().mockResolvedValue(false);
    const setAutoLaunch = vi.fn().mockResolvedValue(true);
    window.cleaDesktop = {
      isElectron: true,
      getConnection: async () => null,
      getAutoLaunch,
      setAutoLaunch,
    };
    useCleaStore.setState({ loadSettings });

    try {
      render(
        <ThemeProvider>
          <SettingsView />
        </ThemeProvider>,
      );
      expect(screen.getByText("gemini")).toBeInTheDocument();
      expect(screen.getByText("gemini-3.8-flash")).toBeInTheDocument();
      expect(screen.getByText("ws://127.0.0.1:8765")).toBeInTheDocument();
      expect(screen.getByText("Ask + confirm")).toBeInTheDocument();

      const toggle = screen.getByRole("switch", { name: /Launch Clea at login/i });
      expect(toggle).toHaveAttribute("aria-checked", "false");
      fireEvent.click(toggle);
      await waitFor(() => expect(setAutoLaunch).toHaveBeenCalledWith(true));
      await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
    } finally {
      delete window.cleaDesktop;
    }
  });

  it("toggles CommandPalette on Ctrl+K", () => {
    render(
      <ThemeProvider>
        <CommandPalette />
      </ThemeProvider>,
    );

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(useCleaStore.getState().commandPaletteOpen).toBe(true);
    expect(screen.getByPlaceholderText(/Type a command/i)).toBeInTheDocument();
  });

  it("sends a prompt from QuickAskWindow and closes on Escape", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    const closeSpy = vi.fn();
    window.cleaDesktop = {
      isElectron: true,
      getConnection: async () => null,
      closeQuickAsk: closeSpy,
    };
    useCleaStore.setState({ sendMessage: sendSpy });

    render(<QuickAskWindow />);
    const input = screen.getByLabelText("Quick ask Clea");
    fireEvent.change(input, { target: { value: "Quick question" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(sendSpy).toHaveBeenCalledWith("Quick question");

    fireEvent.keyDown(window, { key: "Escape" });
    expect(closeSpy).toHaveBeenCalledTimes(1);
    delete window.cleaDesktop;
  });

  it("renders and dismisses daemon error events in the shell", () => {
    const connectSpy = vi.fn();
    const disconnectSpy = vi.fn();
    useCleaStore.setState({ connect: connectSpy, disconnect: disconnectSpy });

    render(<App />);
    act(() => {
      useCleaStore.getState().applyEvent({
        frame_type: "event",
        event: "error",
        data: { message: "Test daemon error", code: "invalid_frame" },
      });
    });

    expect(screen.getByRole("alert")).toHaveTextContent("Test daemon error");
    fireEvent.click(screen.getByRole("button", { name: /Dismiss error/i }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders circular inline SVG avatar in Sidebar with accent status ring when connected and muted gray when disconnected", () => {
    useCleaStore.setState({ connectionState: "connected" });
    const { rerender } = render(
      <ThemeProvider>
        <Sidebar />
      </ThemeProvider>,
    );

    const avatar = screen.getByTestId("sidebar-avatar");
    expect(avatar).toHaveClass("w-7", "h-7", "rounded-full", "overflow-hidden");
    expect(avatar.className).toContain("ring-[var(--accent)]");
    expect(avatar.querySelector("svg")).not.toBeNull();

    act(() => {
      useCleaStore.setState({ connectionState: "daemon_offline" });
    });
    rerender(
      <ThemeProvider>
        <Sidebar />
      </ThemeProvider>,
    );

    expect(avatar.className).not.toContain("ring-[var(--accent)]");
    expect(avatar.className).toContain("ring-zinc-500/60");
  });

  it("filters Sidebar conversations live via the search box", () => {
    useCleaStore.setState({
      conversations: [
        {
          date: "2026-11-12",
          session_id: "hist-1",
          title: "Morning playlist",
          turns: 2,
          last_time: "09:15:00",
        },
        {
          date: "2026-11-11",
          session_id: "hist-2",
          title: "Fix printer driver",
          turns: 4,
          last_time: "14:20:00",
        },
      ],
    });

    render(
      <ThemeProvider>
        <Sidebar />
      </ThemeProvider>,
    );

    const searchInput = screen.getByLabelText("Search conversations");
    fireEvent.change(searchInput, { target: { value: "printer" } });
    expect(screen.getByText("Fix printer driver")).toBeInTheDocument();
    expect(screen.queryByText("Morning playlist")).toBeNull();

    fireEvent.click(screen.getByLabelText("Clear search"));
    expect(screen.getByText("Morning playlist")).toBeInTheDocument();
  });

  it("clears horizontal space on the ChatView composer when the voice call overlay is open", () => {
    const connectSpy = vi.fn();
    const disconnectSpy = vi.fn();
    useCleaStore.setState({
      connect: connectSpy,
      disconnect: disconnectSpy,
      connectionState: "connected",
      activeView: "chat",
      callOverlayOpen: false,
    });

    render(<App />);
    const composerContainer = screen.getByTestId("chat-composer-container");
    expect(composerContainer.className).toContain("px-6");
    expect(composerContainer.className).not.toContain("pr-68");

    const footer = screen.getByTestId("sidebar-footer");
    expect(footer).toHaveClass("shrink-0");
    const voiceBtn = screen.getByRole("button", { name: /^Voice$/i });
    expect(voiceBtn).toHaveClass("h-7", "shrink-0");

    act(() => {
      useCleaStore.setState({ callOverlayOpen: true });
    });
    expect(composerContainer.className).toContain("pl-6");
    expect(composerContainer.className).toContain("pr-68");
    expect(composerContainer.className).not.toContain("px-6");
  });

  it("toggles Companion Log from ActivityView header button", () => {
    useCleaStore.setState({ activeView: "activity" });
    render(<ActivityView />);

    const companionBtn = screen.getByRole("button", { name: /Companion Log/i });
    expect(companionBtn).toBeInTheDocument();

    fireEvent.click(companionBtn);
    expect(useCleaStore.getState().activeView).toBe("voice");

    act(() => {
      useCleaStore.getState().toggleCompanionLog();
    });
    expect(useCleaStore.getState().activeView).toBe("activity");
  });

  it("toggles Companion Log via Ctrl+L and Cmd+L shortcuts and ignores typing in input/textarea", () => {
    const connectSpy = vi.fn();
    const disconnectSpy = vi.fn();
    useCleaStore.setState({
      connect: connectSpy,
      disconnect: disconnectSpy,
      connectionState: "connected",
      activeView: "chat",
      previousView: "chat",
    });

    const { container } = render(<App />);

    // Ctrl+L opens voice Companion Log
    fireEvent.keyDown(window, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("voice");

    // Ctrl+L closes voice Companion Log back to chat
    fireEvent.keyDown(window, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // Meta+L (Cmd+L) works as well
    fireEvent.keyDown(window, { key: "l", metaKey: true });
    expect(useCleaStore.getState().activeView).toBe("voice");

    fireEvent.keyDown(window, { key: "l", metaKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When Shift or Alt is combined (e.g. Ctrl+Shift+L or Ctrl+Alt+L), ignore
    fireEvent.keyDown(window, { key: "l", ctrlKey: true, shiftKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    fireEvent.keyDown(window, { key: "l", ctrlKey: true, altKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When focus is inside an input, Ctrl+L should be ignored
    const input = document.createElement("input");
    container.appendChild(input);
    input.focus();
    fireEvent.keyDown(input, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When focus is inside a textarea, Ctrl+L should be ignored
    const textarea = document.createElement("textarea");
    container.appendChild(textarea);
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When focus is inside a select, Ctrl+L should be ignored
    const select = document.createElement("select");
    container.appendChild(select);
    select.focus();
    fireEvent.keyDown(select, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When event is defaultPrevented, Ctrl+L should be ignored
    const preventedEvent = new KeyboardEvent("keydown", {
      key: "l",
      ctrlKey: true,
      cancelable: true,
    });
    preventedEvent.preventDefault();
    window.dispatchEvent(preventedEvent);
    expect(useCleaStore.getState().activeView).toBe("chat");

    // When focus is inside a contenteditable element, Ctrl+L should be ignored
    const editable = document.createElement("div");
    editable.setAttribute("contenteditable", "true");
    container.appendChild(editable);
    editable.focus();
    fireEvent.keyDown(editable, { key: "l", ctrlKey: true });
    expect(useCleaStore.getState().activeView).toBe("chat");
  });
});
