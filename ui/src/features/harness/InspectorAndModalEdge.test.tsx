import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider } from "@/lib/theme";
import { useHarnessStore } from "@/protocol/harnessStore";
import type { HarnessAdapterInfo, HarnessRunSummary } from "@/protocol/types";
import { InspectorPanel } from "./InspectorPanel";
import { NewAgentModal } from "./NewAgentModal";

function makeLegacyRun(overrides: Partial<HarnessRunSummary> = {}): HarnessRunSummary {
  return {
    run_id: "run-legacy-agy",
    title: "Legacy Antigravity Run",
    status: "succeeded",
    adapter: "antigravity",
    active_model: null,
    effort: "low",
    goal_mode: "auto",
    cli_session_id: null,
    attachments: [],
    interaction_mode: "execute",
    permission_mode: "auto_workspace_edits",
    model_route: "auto",
    workspace_path: null,
    branch_name: null,
    provider_route: "antigravity",
    source_chat_session_id: null,
    goal: "Summarize PR B",
    steps_taken: 1,
    max_steps: 35,
    goal_verified: true,
    verification_scope: "dispatch_only",
    input_tokens: 9400,
    output_tokens: 1200,
    cloud_tokens: 0,
    last_hop_input_tokens: 0,
    last_hop_output_tokens: 0,
    latest_seq: 3,
    summary: "Done",
    error: null,
    created_at: "2026-12-30T05:00:00Z",
    updated_at: "2026-12-30T05:00:05Z",
    finished_at: "2026-12-30T05:00:05Z",
    ...overrides,
  };
}

const HEALTHY_ADAPTERS: HarnessAdapterInfo[] = [
  {
    adapter: "clea_local",
    label: "Clea Local",
    command: "qwen3.5:4b",
    available: true,
    description: "Built-in local TaskPlanner.",
  },
  {
    adapter: "antigravity",
    label: "Antigravity",
    command: "agy",
    available: true,
    description: "Local Antigravity CLI.",
  },
  {
    adapter: "antigravity_ssh",
    label: "Antigravity (SSH)",
    command: "ssh",
    available: true,
    description: "Remote Antigravity CLI over SSH.",
    ssh_hosts: [],
  },
];

describe("InspectorPanel & NewAgentModal PR B edge cases", () => {
  beforeEach(() => {
    useHarnessStore.getState().reset();
  });

  it("keeps Inspector last-hop context consistent with badge when last_hop_* tokens are 0 on legacy runs", () => {
    const run = makeLegacyRun();
    useHarnessStore.setState({
      activeRunId: run.run_id,
      runsById: { [run.run_id]: run },
      runOrder: [run.run_id],
    });

    render(
      <ThemeProvider>
        <InspectorPanel activeTab="context" onTabChange={vi.fn()} width={340} onClose={vi.fn()} />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("inspector-runtime-label")).toHaveTextContent("Antigravity (agy)");
    expect(screen.getByTestId("inspector-last-hop-tokens")).toHaveTextContent("9.4K in · 1.2K out");
    expect(screen.getByTestId("inspector-cumulative-tokens")).toHaveTextContent(
      "10.6K (9.4K in · 1.2K out)",
    );
  });

  it("switches NewAgentModal default from clea_local to antigravity when adapters load asynchronously, unless user picked explicitly", () => {
    // Mount modal while adapters have not loaded yet (reportedAdapters = [])
    useHarnessStore.setState({ adapters: [] });

    render(
      <ThemeProvider>
        <NewAgentModal open onOpenChange={vi.fn()} />
      </ThemeProvider>,
    );

    const radioGroup = screen.getByRole("radiogroup", { name: "Select CLI adapter" });
    const localRadio = within(radioGroup).getByRole("radio", { name: /^Clea Local/i });
    const agyRadio = within(radioGroup).getByRole("radio", { name: /^Antigravity(?!\s*\(SSH\))/i });
    expect(localRadio).toHaveAttribute("aria-checked", "true");
    expect(agyRadio).toHaveAttribute("aria-checked", "false");

    // Adapters finish loading asynchronously -> modal updates to healthy local antigravity
    act(() => {
      useHarnessStore.setState({ adapters: HEALTHY_ADAPTERS });
    });
    expect(agyRadio).toHaveAttribute("aria-checked", "true");
    expect(localRadio).toHaveAttribute("aria-checked", "false");

    // Once user explicitly picks Clea Local, subsequent adapter updates keep user's choice
    fireEvent.click(localRadio);
    expect(localRadio).toHaveAttribute("aria-checked", "true");
    act(() => {
      useHarnessStore.setState({ adapters: [...HEALTHY_ADAPTERS] });
    });
    expect(localRadio).toHaveAttribute("aria-checked", "true");
  });
});
