import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { resolveToolRiskLevel } from "@/protocol/store";
import { ToolCallCard } from "./ToolCallCard";

describe("ToolCallCard", () => {
  it("starts collapsed and expands to reveal arguments and output", () => {
    render(
      <ToolCallCard
        call={{
          callId: "c1",
          name: "get_system_info",
          arguments: { include_platform_details: false },
          riskLevel: "read_only",
          status: "done",
          output: '{"local_time":"2026-11-12T17:00:00"}',
          durationMs: 14,
        }}
      />,
    );

    expect(screen.getByText("get_system_info")).toBeInTheDocument();
    expect(screen.getByText("14 ms")).toBeInTheDocument();
    expect(screen.queryByText(/include_platform_details/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByText(/include_platform_details/)).toBeInTheDocument();
    expect(screen.getByText(/local_time/)).toBeInTheDocument();
  });

  it("renders a reversible badge for mutating OS tools", () => {
    const mutatingTools = ["gui_action", "open_url", "ui_act"] as const;
    for (const toolName of mutatingTools) {
      const { unmount } = render(
        <ToolCallCard
          call={{
            callId: `c-${toolName}`,
            name: toolName,
            arguments: {},
            riskLevel: "reversible",
            status: "done",
          }}
        />,
      );

      expect(screen.getByText(toolName)).toBeInTheDocument();
      const badge = screen.getByText("reversible");
      expect(badge).toBeInTheDocument();
      expect(badge.className).toContain("amber");
      unmount();
    }
  });

  it("resolves persisted and settings-backed risk levels for transcript tool calls", () => {
    const tools = [
      { name: "gui_action", description: "", risk_level: "reversible" as const },
      { name: "open_url", description: "", risk_level: "reversible" as const },
      { name: "ui_act", description: "", risk_level: "reversible" as const },
      { name: "ui_snapshot", description: "", risk_level: "read_only" as const },
      { name: "locate_visual_target", description: "", risk_level: "reversible" as const },
    ];

    expect(resolveToolRiskLevel({ name: "gui_action", risk_level: "reversible" })).toBe(
      "reversible",
    );
    expect(resolveToolRiskLevel({ name: "open_url", arguments: { url: "spotify:home" } }, tools)).toBe(
      "reversible",
    );
    expect(resolveToolRiskLevel({ name: "ui_act", arguments: { ref: "o1" } }, tools)).toBe(
      "reversible",
    );
    expect(resolveToolRiskLevel({ name: "ui_snapshot" }, tools)).toBe("read_only");
    expect(
      resolveToolRiskLevel(
        { name: "locate_visual_target", arguments: { target_description: "Play", action: "locate" } },
        tools,
      ),
    ).toBe("read_only");
    expect(
      resolveToolRiskLevel(
        { name: "locate_visual_target", arguments: { target_description: "Play", action: "click" } },
        tools,
      ),
    ).toBe("reversible");
    // RPC-prefixed tool names and pre-settings-load legacy transcripts must not fall back to read_only
    expect(resolveToolRiskLevel({ name: "os.gui_action", arguments: { action: "click_at" } }, tools)).toBe(
      "reversible",
    );
    expect(
      resolveToolRiskLevel(
        { name: "os.locate_visual_target", arguments: { target_description: "Play", action: "click" } },
        tools,
      ),
    ).toBe("reversible");
    expect(resolveToolRiskLevel({ name: "gui_action", arguments: { action: "press" } })).toBe(
      "reversible",
    );
    expect(resolveToolRiskLevel({ name: "open_url", arguments: { url: "spotify:home" } })).toBe(
      "reversible",
    );
    expect(resolveToolRiskLevel({ name: "ui_act", arguments: { ref: "o1" } })).toBe("reversible");
  });
});
