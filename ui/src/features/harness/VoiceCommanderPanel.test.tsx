import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WebSocketLike } from "@/protocol/client";
import { useHarnessStore } from "@/protocol/harnessStore";
import { useCleaStore, type CleaStoreState } from "@/protocol/store";
import type { ChatMessage, TranscriptData } from "@/protocol/types";
import { VoiceCommanderPanel } from "./VoiceCommanderPanel";

class MockWebSocket implements WebSocketLike {
  readyState = 0;
  sent: Array<{ id: string; method: string; params?: Record<string, unknown> }> = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent<unknown>) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;

  send(data: string): void {
    const parsed = JSON.parse(data) as {
      frame_type?: string;
      id?: string;
      method?: string;
      params?: Record<string, unknown>;
    };
    if (parsed.frame_type === "request" && parsed.id && parsed.method) {
      this.sent.push({ id: parsed.id, method: parsed.method, params: parsed.params });
    }
  }

  close(): void {
    this.readyState = 3;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.(new Event("open"));
  }

  respond(id: string, result: unknown): void {
    this.onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({ frame_type: "response", id, ok: true, result }),
      }),
    );
  }
}

const originalSendMessage = useCleaStore.getState().sendMessage;
const originalStartVoiceCall = useCleaStore.getState().startVoiceCall;
const originalEndVoiceCall = useCleaStore.getState().endVoiceCall;

function resetStores() {
  useHarnessStore.getState().reset();
  useCleaStore.setState({
    connectionState: "connected",
    activeView: "harness",
    sessionId: "sess-commander-1",
    messages: [],
    sending: false,
    voiceState: "idle",
    callState: "idle",
    voiceError: null,
    voiceTranscripts: [],
    callOverlayOpen: false,
  });
}

describe("VoiceCommanderPanel", () => {
  let startVoiceCallSpy: ReturnType<typeof vi.fn<() => Promise<void>>>;
  let endVoiceCallSpy: ReturnType<typeof vi.fn<() => Promise<void>>>;
  let sendMessageSpy: ReturnType<typeof vi.fn<CleaStoreState["sendMessage"]>>;
  let originalCleaDesktop: Window["cleaDesktop"];

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    originalCleaDesktop = window.cleaDesktop;
    delete window.cleaDesktop;

    resetStores();
    startVoiceCallSpy = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    endVoiceCallSpy = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    sendMessageSpy = vi.fn<CleaStoreState["sendMessage"]>().mockResolvedValue(undefined);

    useCleaStore.setState({
      startVoiceCall: startVoiceCallSpy,
      endVoiceCall: endVoiceCallSpy,
      sendMessage: sendMessageSpy,
    });
  });

  afterEach(() => {
    cleanup();
    useCleaStore.getState().disconnect();
    useCleaStore.setState({
      sendMessage: originalSendMessage,
      startVoiceCall: originalStartVoiceCall,
      endVoiceCall: originalEndVoiceCall,
    });
    if (originalCleaDesktop !== undefined) {
      window.cleaDesktop = originalCleaDesktop;
    } else {
      delete window.cleaDesktop;
    }
    vi.restoreAllMocks();
  });

  it("handles Push-to-Talk pointer hold and guards against duplicate start/stop", () => {
    const { unmount } = render(
      <VoiceCommanderPanel
        width={380}
        activeWorkspacePath="/workspace/clea"
        onFocusAgent={vi.fn()}
      />,
    );

    const panel = screen.getByTestId("harness-commander-panel");
    expect(panel).toHaveStyle({ width: "380px" });
    expect(screen.getByTestId("commander-voice-status")).toHaveTextContent("Ready");

    const pttButton = screen.getByTestId("commander-ptt-button");
    fireEvent.pointerDown(pttButton, { button: 0 });
    fireEvent.pointerDown(pttButton, { button: 0 }); // duplicate guarded
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(1);

    fireEvent.pointerUp(pttButton);
    fireEvent.pointerUp(window); // duplicate guarded
    expect(endVoiceCallSpy).toHaveBeenCalledTimes(1);

    // Hold again, then release via blur / pointerCancel
    fireEvent.pointerDown(pttButton, { button: 0 });
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(2);
    fireEvent.pointerCancel(pttButton);
    expect(endVoiceCallSpy).toHaveBeenCalledTimes(2);

    // Hold again and unmount — must clean up active PTT hold
    fireEvent.pointerDown(pttButton, { button: 0 });
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(3);
    unmount();
    expect(endVoiceCallSpy).toHaveBeenCalledTimes(3);
  });

  it("supports Alt+Space keyboard Push-to-Talk outside editable inputs", () => {
    render(<VoiceCommanderPanel width={380} activeWorkspacePath={null} onFocusAgent={vi.fn()} />);

    // Pressing Alt+Space while focused in the composer textarea must NOT trigger PTT
    const textarea = screen.getByLabelText("Ask Clea or command agents");
    textarea.focus();
    fireEvent.keyDown(textarea, { key: " ", code: "Space", altKey: true });
    expect(startVoiceCallSpy).not.toHaveBeenCalled();

    // Blur textarea and press Alt+Space on window -> starts PTT once
    textarea.blur();
    fireEvent.keyDown(window, { key: " ", code: "Space", altKey: true });
    fireEvent.keyDown(window, { key: " ", code: "Space", altKey: true, repeat: true });
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(1);

    // Release Space -> ends PTT once
    fireEvent.keyUp(window, { key: " ", code: "Space", altKey: true });
    fireEvent.keyUp(window, { key: "Alt", code: "AltLeft" });
    expect(endVoiceCallSpy).toHaveBeenCalledTimes(1);
  });

  it("toggles Always-On listening mode and reflects live voice display states", () => {
    render(<VoiceCommanderPanel width={380} activeWorkspacePath={null} onFocusAgent={vi.fn()} />);

    const alwaysOnTab = screen.getByTestId("commander-mode-always-on");
    const pttTab = screen.getByTestId("commander-mode-ptt");

    fireEvent.click(alwaysOnTab);
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("commander-always-on-toggle")).toBeInTheDocument();

    // Verify derived voice states
    act(() => {
      useCleaStore.setState({ callState: "active", voiceState: "listening" });
    });
    expect(screen.getByTestId("commander-voice-status")).toHaveTextContent("Listening");

    act(() => {
      useCleaStore.setState({ voiceState: "thinking" });
    });
    expect(screen.getByTestId("commander-voice-status")).toHaveTextContent("Thinking");

    act(() => {
      useCleaStore.setState({ voiceState: "speaking" });
    });
    expect(screen.getByTestId("commander-voice-status")).toHaveTextContent("Speaking");

    act(() => {
      useCleaStore.setState({ voiceState: "error", voiceError: "Voice service unavailable" });
    });
    expect(screen.getByTestId("commander-voice-status")).toHaveTextContent("Error");
    expect(screen.getByRole("alert")).toHaveTextContent("Voice service unavailable");

    // Switching back to PTT ends the continuous voice call
    fireEvent.click(pttTab);
    expect(endVoiceCallSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("commander-ptt-button")).toBeInTheDocument();
  });

  it("resets Always-On state on startup error or remote call end so clicking retries startVoiceCall", async () => {
    render(<VoiceCommanderPanel width={380} activeWorkspacePath={null} onFocusAgent={vi.fn()} />);

    // 1. Always-On start fails (voiceState="error", callState="idle")
    startVoiceCallSpy.mockImplementationOnce(async () => {
      useCleaStore.setState({
        callState: "idle",
        voiceState: "error",
        voiceError: "Voice process offline",
      });
    });

    fireEvent.click(screen.getByTestId("commander-mode-always-on"));
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(1);

    await waitFor(() => {
      expect(screen.getByTestId("commander-always-on-toggle")).toHaveTextContent(
        /Always-On paused/i,
      );
    });
    expect(screen.getByTestId("commander-always-on-toggle")).toHaveAttribute(
      "aria-pressed",
      "false",
    );

    // Clicking retry must call startVoiceCall (NOT endVoiceCall), even if already in error state
    startVoiceCallSpy.mockImplementationOnce(async () => {
      useCleaStore.setState({
        callState: "active",
        voiceState: "listening",
        voiceError: null,
      });
    });
    fireEvent.click(screen.getByTestId("commander-always-on-toggle"));
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(2);
    expect(endVoiceCallSpy).not.toHaveBeenCalled();

    await waitFor(() => {
      expect(screen.getByTestId("commander-always-on-toggle")).toHaveTextContent(
        /Always-On active/i,
      );
    });

    // 2. Live call ends remotely (liveVoice drops true -> false)
    act(() => {
      useCleaStore.setState({ callState: "idle", voiceState: "idle", voiceError: null });
    });

    expect(screen.getByTestId("commander-always-on-toggle")).toHaveTextContent(/Always-On paused/i);
    expect(screen.getByTestId("commander-always-on-toggle")).toHaveAttribute(
      "aria-pressed",
      "false",
    );

    // Clicking again restarts startVoiceCall cleanly without calling endVoiceCall
    fireEvent.click(screen.getByTestId("commander-always-on-toggle"));
    expect(startVoiceCallSpy).toHaveBeenCalledTimes(3);
    expect(endVoiceCallSpy).not.toHaveBeenCalled();
  });

  it("renders unified voice + chat feed and clickable agent status pills calling onFocusAgent", () => {
    const onFocusAgent = vi.fn();

    const transcripts: TranscriptData[] = [
      {
        role: "user",
        text: "Spawn a Claude Code agent to fix the auth tests",
        final: true,
        call_id: "call-1",
        timestamp: "2026-12-26T14:00:00Z",
      },
      {
        role: "assistant",
        text: "Starting Claude Code on the auth suite now.",
        final: true,
        call_id: "call-1",
        timestamp: "2026-12-26T14:00:03Z",
      },
    ];

    const messages: ChatMessage[] = [
      {
        id: "msg-u1",
        role: "user",
        content: "Also check the build status",
        streaming: false,
        toolCalls: [],
        approvals: [],
      },
      {
        id: "msg-a1",
        role: "assistant",
        content: "Spawned **Auth Fixer** and sent follow-up instructions.",
        streaming: false,
        toolCalls: [
          {
            callId: "tc-spawn",
            name: "harness_spawn_agent",
            arguments: { adapter: "claude_code", goal: "Fix auth tests" },
            riskLevel: "reversible",
            status: "done",
            output: JSON.stringify({
              ok: true,
              run_id: "run-auth-42",
              title: "Auth Fixer",
              status: "running",
            }),
          },
          {
            callId: "tc-msg",
            name: "harness_message_agent",
            arguments: { run_id: "run-build-7", instruction: "Run pnpm build" },
            riskLevel: "reversible",
            status: "done",
            output: JSON.stringify({ ok: true, accepted: true }),
          },
          {
            callId: "tc-read",
            name: "harness_read_agent",
            arguments: { run_id: "run-read-9" },
            riskLevel: "read_only",
            status: "done",
            output: JSON.stringify({ ok: true, run_id: "run-read-9", title: "Log Reader" }),
          },
          {
            callId: "tc-stop",
            name: "harness_stop_agent",
            arguments: { run_id: "run-stop-3", title: "Old Worker" },
            riskLevel: "reversible",
            status: "done",
            output: JSON.stringify({ ok: true }),
          },
        ],
        approvals: [],
      },
    ];

    useCleaStore.setState({ voiceTranscripts: transcripts, messages });

    render(
      <VoiceCommanderPanel
        width={400}
        activeWorkspacePath="/workspace/clea"
        onFocusAgent={onFocusAgent}
      />,
    );

    // Voice transcripts rendered
    expect(screen.getByText("Spawn a Claude Code agent to fix the auth tests")).toBeInTheDocument();
    expect(screen.getByText("Starting Claude Code on the auth suite now.")).toBeInTheDocument();

    // Chat messages rendered (including markdown content)
    expect(screen.getByText("Also check the build status")).toBeInTheDocument();
    expect(screen.getByText("Auth Fixer", { selector: "strong" })).toBeInTheDocument();

    // Clickable agent pills focus the extracted run_id
    const spawnPill = screen.getByTestId("commander-agent-pill-run-auth-42");
    expect(spawnPill).toHaveTextContent(/Spawned/i);
    fireEvent.click(spawnPill);
    expect(onFocusAgent).toHaveBeenCalledWith("run-auth-42");

    const msgPill = screen.getByTestId("commander-agent-pill-run-build-7");
    expect(msgPill).toHaveTextContent(/Messaged/i);
    fireEvent.click(msgPill);
    expect(onFocusAgent).toHaveBeenCalledWith("run-build-7");

    const readPill = screen.getByTestId("commander-agent-pill-run-read-9");
    expect(readPill).toHaveTextContent(/Inspected/i);
    fireEvent.click(readPill);
    expect(onFocusAgent).toHaveBeenCalledWith("run-read-9");

    const stopPill = screen.getByTestId("commander-agent-pill-run-stop-3");
    expect(stopPill).toHaveTextContent(/Stopped/i);
    fireEvent.click(stopPill);
    expect(onFocusAgent).toHaveBeenCalledWith("run-stop-3");
  });

  it("supports dropping/removing files and sends structured attachment + workspace context", async () => {
    render(
      <VoiceCommanderPanel
        width={380}
        activeWorkspacePath="/workspace/demo-app"
        onFocusAgent={vi.fn()}
      />,
    );

    const dropzone = screen.getByTestId("commander-attachment-dropzone");
    const tsFile = new File(["export const answer = 42;"], "math.ts", {
      type: "text/typescript",
    });
    const pdfFile = new File(["%PDF-1.4 mock"], "spec.pdf", {
      type: "application/pdf",
    });

    fireEvent.drop(dropzone, {
      dataTransfer: { files: [tsFile, pdfFile] },
    });

    await waitFor(() => {
      expect(screen.getAllByTestId("commander-attachment-chip")).toHaveLength(2);
    });
    expect(screen.getByText("math.ts")).toBeInTheDocument();
    expect(screen.getByText("spec.pdf")).toBeInTheDocument();

    // Remove spec.pdf chip
    fireEvent.click(screen.getByLabelText("Remove spec.pdf"));
    expect(screen.getAllByTestId("commander-attachment-chip")).toHaveLength(1);
    expect(screen.queryByText("spec.pdf")).toBeNull();

    // Type prompt and send
    const textarea = screen.getByLabelText("Ask Clea or command agents");
    fireEvent.change(textarea, { target: { value: "Review this helper" } });
    fireEvent.click(screen.getByLabelText("Send command"));

    expect(sendMessageSpy).toHaveBeenCalledTimes(1);
    const [prompt, image, options] = sendMessageSpy.mock.calls[0] as [
      string,
      unknown,
      { preserveView?: boolean; source?: string; activeWorkspacePath?: string | null } | undefined,
    ];
    expect(prompt).toContain("Review this helper");
    expect(prompt).toContain("[Attached files]");
    expect(prompt).toContain("math.ts");
    expect(prompt).toContain("export const answer = 42;");
    // Workspace path travels as structured metadata (never polluting user_text)
    expect(prompt).not.toContain("[Active Harness workspace:");
    expect(image).toBeUndefined();
    expect(options).toEqual({
      preserveView: true,
      source: "harness_commander",
      activeWorkspacePath: "/workspace/demo-app",
    });

    // Chips cleared after send
    expect(screen.queryByTestId("commander-attachment-chip")).toBeNull();
  });

  it("attaches image data as ChatImageAttachment and supports Electron pickFiles + onSpawnWithAttachments", async () => {
    const onSpawnWithAttachments = vi.fn();
    render(
      <VoiceCommanderPanel
        width={380}
        activeWorkspacePath="/workspace/app"
        onFocusAgent={vi.fn()}
        onSpawnWithAttachments={onSpawnWithAttachments}
      />,
    );

    // Drop a PNG image via browser dropzone
    const fileInput = screen.getByTestId("commander-file-input");
    const pngFile = new File([new Uint8Array([137, 80, 78, 71])], "ui-bug.png", {
      type: "image/png",
    });
    fireEvent.change(fileInput, { target: { files: [pngFile] } });

    await waitFor(() => {
      expect(screen.getByText("ui-bug.png")).toBeInTheDocument();
    });

    const textarea = screen.getByLabelText("Ask Clea or command agents");
    fireEvent.change(textarea, { target: { value: "Inspect this screenshot" } });
    fireEvent.click(screen.getByLabelText("Send command"));

    expect(sendMessageSpy).toHaveBeenCalledTimes(1);
    const [imgPrompt, imageArg, imgOpts] = sendMessageSpy.mock.calls[0] as [
      string,
      { data_base64: string; mime_type: string; name?: string },
      { preserveView?: boolean },
    ];
    expect(imgPrompt).toContain("Inspect this screenshot");
    expect(imgPrompt).toContain("[Attached image: ui-bug.png]");
    expect(imageArg).toBeDefined();
    expect(imageArg.mime_type).toBe("image/png");
    expect(imageArg.data_base64.length).toBeGreaterThan(0);
    expect(imgOpts).toEqual({
      preserveView: true,
      source: "harness_commander",
      activeWorkspacePath: "/workspace/app",
    });

    // Now test Electron window.cleaDesktop.pickFiles + direct spawn callback
    const pickFilesSpy = vi.fn().mockResolvedValue([
      {
        name: "notes.txt",
        path: "/workspace/app/notes.txt",
        mimeType: "text/plain",
        sizeBytes: 24,
        contentPreview: "Refactor parser module.",
      },
    ]);
    window.cleaDesktop = {
      isElectron: true,
      getConnection: vi.fn().mockResolvedValue(null),
      pickFiles: pickFilesSpy,
    };

    fireEvent.click(screen.getByLabelText("Attach files"));
    await waitFor(() => {
      expect(screen.getByText("notes.txt")).toBeInTheDocument();
    });
    expect(pickFilesSpy).toHaveBeenCalledTimes(1);

    fireEvent.change(textarea, { target: { value: "Refactor per notes" } });
    fireEvent.click(screen.getByTestId("commander-spawn-with-attachments"));
    expect(onSpawnWithAttachments).toHaveBeenCalledWith("Refactor per notes", [
      expect.objectContaining({
        name: "notes.txt",
        path: "/workspace/app/notes.txt",
        content_preview: "Refactor parser module.",
      }),
    ]);
  });

  it("blocks sensitive files such as .env from being attached", async () => {
    render(<VoiceCommanderPanel width={380} activeWorkspacePath={null} onFocusAgent={vi.fn()} />);

    const dropzone = screen.getByTestId("commander-attachment-dropzone");
    const envFile = new File(["GEMINI_API_KEY=secret"], ".env", { type: "text/plain" });
    fireEvent.drop(dropzone, { dataTransfer: { files: [envFile] } });

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/Skipped sensitive file: \.env/i);
    });
    expect(screen.queryByTestId("commander-attachment-chip")).toBeNull();
  });

  it("preserves activeView='harness' when sendMessage is called with preserveView: true", async () => {
    useCleaStore.setState({
      sendMessage: originalSendMessage,
      activeView: "harness",
      sessionId: "sess-harness-keep",
    });

    const sock = new MockWebSocket();
    useCleaStore.getState().connect({
      resolveConnection: async () => ({
        ok: true,
        info: { token: "tok", wsUrl: "ws://127.0.0.1:8765" },
      }),
      createWebSocket: () => sock,
    });
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
    sock.open();
    for (let i = 0; i < 6; i += 1) await Promise.resolve();

    useCleaStore.setState({ activeView: "harness", sessionId: "sess-harness-keep" });
    const sendPromise = useCleaStore
      .getState()
      .sendMessage("Spawn a codex agent", undefined, { preserveView: true });
    for (let i = 0; i < 6; i += 1) await Promise.resolve();

    expect(useCleaStore.getState().activeView).toBe("harness");
    const chatReq = sock.sent.find((r) => r.method === "chat.send");
    expect(chatReq).toBeDefined();
    sock.respond(chatReq!.id, { text: "Done", tool_calls: [] });
    await sendPromise;

    expect(useCleaStore.getState().activeView).toBe("harness");
  });

  it("is render-isolated from useHarnessStore streaming updates", () => {
    const onRender = vi.fn();
    const onFocusAgent = vi.fn();

    render(
      <Profiler id="voice-commander-panel" onRender={onRender}>
        <VoiceCommanderPanel
          width={380}
          activeWorkspacePath="/workspace/clea"
          onFocusAgent={onFocusAgent}
        />
      </Profiler>,
    );

    expect(onRender).toHaveBeenCalledTimes(1);

    // Mutate runsById, itemsById, and commandChunksByItem in useHarnessStore
    act(() => {
      useHarnessStore.setState({
        runsById: {
          "run-stream": {
            run_id: "run-stream",
            title: "Streaming Agent",
            status: "running",
          },
        },
        itemsById: {
          "item-stream": {
            item_id: "item-stream",
            kind: "command",
            seq: 1,
            status: "streaming",
            text: "chunk 1",
          },
        },
        commandChunksByItem: {
          "item-stream": {
            runId: "run-stream",
            itemId: "item-stream",
            chunks: [{ stream: "stdout", chunk: "running tests...\n" }],
            totalBytes: 17,
            truncated: false,
          },
        },
      });
    });

    // Panel 3 MUST NOT have re-rendered at all!
    expect(onRender).toHaveBeenCalledTimes(1);
  });

  it("clears draft, attachments, chat messages, and voice transcripts on Clear Chat while preserving harness view", async () => {
    const originalNewSession = useCleaStore.getState().newSession;
    const newSessionSpy = vi.fn().mockImplementation(async () => {
      useCleaStore.setState({
        sessionId: "sess-commander-2",
        messages: [],
        voiceTranscripts: [],
      });
    });
    useCleaStore.setState({
      newSession: newSessionSpy,
      activeView: "harness",
      sessionId: "sess-commander-1",
      messages: [
        {
          id: "m1",
          role: "user",
          content: "Old command",
          streaming: false,
          toolCalls: [],
          approvals: [],
        },
      ],
      voiceTranscripts: [
        {
          role: "user",
          text: "Old voice line",
          final: true,
          call_id: "c1",
          timestamp: "2026-12-27T00:00:00Z",
        },
      ],
    });

    render(
      <VoiceCommanderPanel
        width={380}
        activeWorkspacePath="/workspace/clea"
        onFocusAgent={vi.fn()}
      />,
    );

    const textarea = screen.getByLabelText("Ask Clea or command agents");
    fireEvent.change(textarea, { target: { value: "unsent text" } });

    const clearBtn = screen.getByTestId("commander-clear-chat");
    expect(clearBtn).not.toBeDisabled();
    fireEvent.click(clearBtn);

    expect(textarea).toHaveValue("");
    expect(newSessionSpy).toHaveBeenCalledWith({ preserveView: true, clearVoice: true });
    expect(useCleaStore.getState().activeView).toBe("harness");
    expect(useCleaStore.getState().messages).toEqual([]);
    expect(useCleaStore.getState().voiceTranscripts).toEqual([]);

    // Also verify real store newSession({ preserveView: true, clearVoice: true }) vs default
    useCleaStore.setState({
      newSession: originalNewSession,
      activeView: "harness",
      voiceTranscripts: [
        {
          role: "assistant",
          text: "Keep me on default newSession",
          final: true,
          call_id: "c2",
          timestamp: "2026-12-27T00:01:00Z",
        },
      ],
    });

    await act(async () => {
      await useCleaStore.getState().newSession({ preserveView: true });
    });
    expect(useCleaStore.getState().activeView).toBe("harness");
    expect(useCleaStore.getState().voiceTranscripts).toHaveLength(1);

    await act(async () => {
      await useCleaStore.getState().newSession({ preserveView: true, clearVoice: true });
    });
    expect(useCleaStore.getState().activeView).toBe("harness");
    expect(useCleaStore.getState().voiceTranscripts).toEqual([]);

    // Button disables when no feed items and no sessionId
    act(() => {
      useCleaStore.setState({ sessionId: null, messages: [], voiceTranscripts: [] });
    });
    expect(screen.getByTestId("commander-clear-chat")).toBeDisabled();
  });

  it("renders inline ApprovalCard for msg.approvals, shows pending header badge, and wires respondApproval", async () => {
    const respondApprovalSpy = vi.fn().mockResolvedValue(undefined);
    useCleaStore.setState({
      respondApproval: respondApprovalSpy,
      messages: [
        {
          id: "m-approval-1",
          role: "assistant",
          content: "",
          streaming: true,
          toolCalls: [
            {
              callId: "tc-kill-port",
              name: "system_diagnostics",
              arguments: { kill_port_process: true, port: 8080 },
              riskLevel: "destructive",
              status: "running",
            },
          ],
          approvals: [
            {
              approvalId: "appr-123",
              callId: "tc-kill-port",
              tool: "system_diagnostics",
              arguments: { kill_port_process: true, port: 8080 },
              riskLevel: "destructive",
              timeoutSeconds: 120,
              status: "pending",
            },
          ],
        },
      ],
    });

    render(
      <VoiceCommanderPanel
        width={380}
        activeWorkspacePath="/workspace/clea"
        onFocusAgent={vi.fn()}
      />,
    );

    // Header displays pending approval badge
    const badge = screen.getByTestId("commander-pending-approvals-badge");
    expect(badge).toHaveTextContent("1 pending");

    // Inline ApprovalCard renders inside CommanderFeed
    const container = screen.getByTestId("commander-inline-approvals");
    expect(container).toBeInTheDocument();
    expect(screen.getByText(/Approval required:/i)).toBeInTheDocument();
    expect(
      screen.getByRole("region", { name: /Approval request for system_diagnostics/i }),
    ).toBeInTheDocument();

    // Destructive requires two-click confirmation before calling respondApproval
    fireEvent.click(screen.getByRole("button", { name: /^Allow$/i }));
    expect(respondApprovalSpy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Confirm Destructive Action/i }));
    expect(respondApprovalSpy).toHaveBeenCalledWith("appr-123", "allow");

    // Once approval resolves, pending badge disappears
    act(() => {
      useCleaStore.setState((prev) => ({
        messages: prev.messages.map((m) => ({
          ...m,
          approvals: m.approvals.map((a) => ({
            ...a,
            status: "resolved" as const,
            decision: "allow" as const,
            reason: "user" as const,
          })),
        })),
      }));
    });
    expect(screen.queryByTestId("commander-pending-approvals-badge")).toBeNull();
  });
});
