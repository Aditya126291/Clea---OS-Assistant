import {
  Activity,
  BookOpen,
  GitBranch,
  LayoutGrid,
  Monitor,
  Moon,
  Plus,
  Settings,
  Sun,
  Wrench,
  X,
} from "lucide-react";
import { memo, useState, type FormEvent } from "react";
import { ModeSidebarHeader } from "@/components/layout/ModeSidebarHeader";
import { Button } from "@/components/ui/button";
import { useTheme } from "@/lib/theme-context";
import { cn } from "@/lib/utils";
import {
  useHarnessActiveProjectPath,
  useHarnessFocusedRunId,
  useHarnessProjects,
  useHarnessRun,
  useHarnessRunOrder,
  useHarnessSelectedNav,
  useHarnessStore,
} from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type { HarnessRunStatus, VoiceState } from "@/protocol/types";

function formatVoiceStatus(voiceState: VoiceState): string {
  switch (voiceState) {
    case "listening":
      return "Listening";
    case "thinking":
      return "Thinking";
    case "speaking":
      return "Speaking";
    case "reconnecting":
      return "Connecting";
    case "error":
      return "Voice error";
    case "idle":
    default:
      return "Ready";
  }
}

function agentDotClass(status: HarnessRunStatus | undefined): string {
  switch (status) {
    case "running":
    case "queued":
    case "awaiting_plan":
      return "bg-[var(--accent)]";
    case "awaiting_approval":
    case "paused":
      return "bg-[var(--warning)]";
    case "succeeded":
      return "bg-[var(--success)]";
    case "failed":
      return "bg-[var(--danger)]";
    case "cancelled":
    default:
      return "bg-[var(--text-subtle)]";
  }
}

/** Narrowly subscribed agent row — never re-renders on streaming item_delta or command_output. */
const SidebarAgentRow = memo(function SidebarAgentRow({ runId }: { runId: string }) {
  const run = useHarnessRun(runId);
  const focusedRunId = useHarnessFocusedRunId();
  const selectedNav = useHarnessSelectedNav();
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setFocusedRunId = useHarnessStore((s) => s.setFocusedRunId);
  const openRun = useHarnessStore((s) => s.openRun);

  if (!run) return null;

  const isSelected = selectedNav === "workspace" && focusedRunId === runId;

  return (
    <li>
      <button
        type="button"
        onClick={() => {
          setSelectedNav("workspace");
          setFocusedRunId(focusedRunId === runId ? null : runId);
          void openRun(runId);
        }}
        title={run.title || run.goal || run.run_id}
        className={cn(
          "flex w-full items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-left text-[13px] transition-colors cursor-pointer",
          isSelected
            ? "bg-[var(--accent-soft)] font-medium text-[var(--text)]"
            : "text-[var(--text-muted)] hover:bg-[var(--surface)]/75 hover:text-[var(--text)]",
        )}
      >
        <span
          aria-hidden="true"
          className={cn(
            "h-2 w-2 shrink-0 rounded-full",
            agentDotClass(run.status),
            (run.status === "running" || run.status === "queued") && "animate-pulse",
          )}
        />
        <span className="truncate">{run.title || run.goal || run.run_id}</span>
      </button>
    </li>
  );
});

export const HarnessSidebar = memo(function HarnessSidebar() {
  const selectedNav = useHarnessSelectedNav();
  const projects = useHarnessProjects();
  const activeProjectPath = useHarnessActiveProjectPath();
  const runOrder = useHarnessRunOrder();
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setActiveProject = useHarnessStore((s) => s.setActiveProject);
  const setFocusedRunId = useHarnessStore((s) => s.setFocusedRunId);
  const addProject = useHarnessStore((s) => s.addProject);
  const removeProject = useHarnessStore((s) => s.removeProject);

  const connectionState = useCleaStore((s) => s.connectionState);
  const voiceState = useCleaStore((s) => s.voiceState);
  const setActiveView = useCleaStore((s) => s.setActiveView);
  const setCommandPaletteOpen = useCleaStore((s) => s.setCommandPaletteOpen);

  const { preference, cycleTheme } = useTheme();
  const ThemeIcon = preference === "dark" ? Moon : preference === "light" ? Sun : Monitor;

  const [addingInline, setAddingInline] = useState(false);
  const [inlinePath, setInlinePath] = useState("");
  const [submittingProject, setSubmittingProject] = useState(false);

  const handleAddProjectClick = async () => {
    const picker = typeof window !== "undefined" ? window.cleaDesktop?.pickFolder : undefined;
    if (picker) {
      const picked = await picker();
      if (picked && picked.trim()) {
        await addProject(picked.trim());
      }
      return;
    }
    setAddingInline((prev) => !prev);
  };

  const handleInlineSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = inlinePath.trim();
    if (!trimmed || submittingProject) return;
    setSubmittingProject(true);
    try {
      const created = await addProject(trimmed);
      if (created) {
        setInlinePath("");
        setAddingInline(false);
      }
    } finally {
      setSubmittingProject(false);
    }
  };

  const hasFolderPicker = Boolean(typeof window !== "undefined" && window.cleaDesktop?.pickFolder);
  const isConnected = connectionState === "connected";

  return (
    <aside
      aria-label="Harness navigation"
      data-testid="harness-sidebar"
      className="flex h-full w-64 shrink-0 flex-col border-r border-[var(--border)] bg-[var(--bg-subtle)]"
    >
      {/* Shared Clea Brand + Chat | Harness Switch */}
      <ModeSidebarHeader
        mode="harness"
        connectionState={connectionState}
        onSelectMode={(next) => {
          if (next === "chat") {
            setActiveView("chat");
          } else {
            setSelectedNav("workspace");
          }
        }}
        onOpenCommandPalette={() => setCommandPaletteOpen(true)}
        navAriaLabel="Harness mode switch"
      />

      {/* Scrollable Projects & Agents Lists */}
      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-3 py-1">
        {/* Projects Section */}
        <div>
          <div className="mb-1.5 flex items-center justify-between px-2">
            <button
              type="button"
              onClick={() => setSelectedNav(selectedNav === "projects" ? "workspace" : "projects")}
              aria-current={selectedNav === "projects" ? "page" : undefined}
              className={cn(
                "text-[11px] font-medium transition-colors cursor-pointer",
                selectedNav === "projects"
                  ? "text-[var(--accent)]"
                  : "text-[var(--text-subtle)] hover:text-[var(--text)]",
              )}
            >
              Projects
            </button>

            {hasFolderPicker && (
              <button
                type="button"
                onClick={() => setAddingInline((prev) => !prev)}
                aria-label="Add SSH project"
                title="Add SSH project URI"
                className="rounded-md px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-subtle)] transition-colors hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
              >
                SSH
              </button>
            )}
          </div>

          {projects.length === 0 ? (
            <p className="px-2.5 py-1.5 text-xs text-[var(--text-subtle)]">
              No projects added yet.
            </p>
          ) : (
            <ul aria-label="Local projects" className="space-y-0.5">
              {projects.map((project) => {
                const selected = activeProjectPath === project.path;
                return (
                  <li
                    key={project.project_id}
                    className={cn(
                      "group flex items-center justify-between gap-1 rounded-xl px-2.5 py-1.5 text-[13px] transition-colors",
                      selected
                        ? "bg-[var(--accent-soft)] text-[var(--text)]"
                        : "text-[var(--text-muted)] hover:bg-[var(--surface)]/75 hover:text-[var(--text)]",
                    )}
                  >
                    <button
                      type="button"
                      onClick={() => {
                        setActiveProject(project.path);
                        setSelectedNav("workspace");
                      }}
                      title={project.path}
                      aria-pressed={selected}
                      className="flex min-w-0 flex-1 items-center gap-2.5 text-left cursor-pointer"
                    >
                      {selected && (
                        <span
                          aria-hidden="true"
                          className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--accent)]"
                        />
                      )}
                      <span className={cn("truncate", selected ? "font-medium" : "font-normal")}>
                        {project.name}
                      </span>
                    </button>
                    <button
                      type="button"
                      aria-label={`Remove project ${project.name}`}
                      title={`Remove ${project.name}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        void removeProject(project.project_id);
                      }}
                      className="shrink-0 rounded-lg p-0.5 text-[var(--text-subtle)] opacity-0 transition-opacity hover:bg-[var(--surface-elevated)] hover:text-[var(--danger)] group-hover:opacity-100 focus:opacity-100 cursor-pointer"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          {addingInline && (
            <form onSubmit={(e) => void handleInlineSubmit(e)} className="mt-2 space-y-1.5 px-1">
              <input
                type="text"
                autoFocus
                value={inlinePath}
                onChange={(e) => setInlinePath(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape") {
                    setAddingInline(false);
                    setInlinePath("");
                  }
                }}
                placeholder="Folder path or ssh://host/path…"
                aria-label="Project folder or SSH URI"
                className="h-8 w-full rounded-xl border border-[var(--accent-border)] bg-[var(--bg)] px-2.5 font-mono text-[11px] text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
              />
              <div className="flex items-center justify-end gap-1">
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setAddingInline(false);
                    setInlinePath("");
                  }}
                  className="h-6.5 px-2 text-[11px]"
                >
                  Cancel
                </Button>
                <Button
                  type="submit"
                  size="sm"
                  disabled={!inlinePath.trim() || submittingProject}
                  className="h-6.5 px-2.5 text-[11px]"
                >
                  Add
                </Button>
              </div>
            </form>
          )}

          <button
            type="button"
            onClick={() => void handleAddProjectClick()}
            aria-label="Add project"
            title="Add project folder"
            className="mt-1 flex w-full items-center gap-2 rounded-xl px-2.5 py-1.5 text-xs text-[var(--text-subtle)] transition-colors hover:bg-[var(--surface)]/75 hover:text-[var(--text)] cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Add project</span>
          </button>
        </div>

        {/* Agents Section */}
        <div>
          <div className="mb-1.5 flex items-center justify-between px-2">
            <button
              type="button"
              onClick={() => setSelectedNav(selectedNav === "agents" ? "workspace" : "agents")}
              aria-current={selectedNav === "agents" ? "page" : undefined}
              className={cn(
                "text-[11px] font-medium transition-colors cursor-pointer",
                selectedNav === "agents"
                  ? "text-[var(--accent)]"
                  : "text-[var(--text-subtle)] hover:text-[var(--text)]",
              )}
            >
              Agents
            </button>

            {selectedNav !== "workspace" && (
              <button
                type="button"
                onClick={() => {
                  setSelectedNav("workspace");
                  setFocusedRunId(null);
                }}
                className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent)] hover:bg-[var(--accent-soft)] cursor-pointer"
              >
                <LayoutGrid className="h-2.5 w-2.5" aria-hidden="true" />
                <span>Grid</span>
              </button>
            )}
          </div>

          {runOrder.length === 0 ? (
            <p className="px-2.5 py-1.5 text-xs text-[var(--text-subtle)]">No agents running.</p>
          ) : (
            <ul aria-label="Active agents" className="space-y-0.5">
              {runOrder.slice(0, 12).map((runId) => (
                <SidebarAgentRow key={runId} runId={runId} />
              ))}
            </ul>
          )}
        </div>
      </div>

      {/* Quiet Sub-View Links (Workflows / Tools) */}
      <nav
        aria-label="Harness sections"
        className="flex shrink-0 items-center gap-1 px-3 py-2 border-t border-[var(--border)]/60"
      >
        <button
          type="button"
          onClick={() => setSelectedNav(selectedNav === "workflows" ? "workspace" : "workflows")}
          aria-current={selectedNav === "workflows" ? "page" : undefined}
          className={cn(
            "flex flex-1 items-center justify-center gap-1.5 rounded-lg py-1.5 text-[11px] font-medium transition-colors cursor-pointer",
            selectedNav === "workflows"
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "text-[var(--text-muted)] hover:bg-[var(--surface)] hover:text-[var(--text)]",
          )}
        >
          <GitBranch className="h-3 w-3" aria-hidden="true" />
          <span>Workflows</span>
        </button>

        <button
          type="button"
          onClick={() => setSelectedNav(selectedNav === "tools" ? "workspace" : "tools")}
          aria-current={selectedNav === "tools" ? "page" : undefined}
          className={cn(
            "flex flex-1 items-center justify-center gap-1.5 rounded-lg py-1.5 text-[11px] font-medium transition-colors cursor-pointer",
            selectedNav === "tools"
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "text-[var(--text-muted)] hover:bg-[var(--surface)] hover:text-[var(--text)]",
          )}
        >
          <Wrench className="h-3 w-3" aria-hidden="true" />
          <span>Tools</span>
        </button>
      </nav>

      {/* Quiet Footer Bar */}
      <footer className="flex shrink-0 items-center justify-between gap-1.5 border-t border-[var(--border)] px-3 py-2.5">
        <div
          data-testid="harness-sidebar-status"
          className="flex min-w-0 items-center gap-2 text-xs text-[var(--text-muted)]"
        >
          <span
            aria-hidden="true"
            className={cn(
              "h-2 w-2 shrink-0 rounded-full",
              isConnected ? "bg-[var(--success)]" : "bg-[var(--text-subtle)]",
            )}
          />
          <span className="truncate font-medium">
            {isConnected ? formatVoiceStatus(voiceState) : "Offline"}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={() => setActiveView("activity")}
            aria-label="Open Activity"
            title="Activity"
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-muted)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
          >
            <Activity className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={() => setActiveView("memory")}
            aria-label="Open Memory"
            title="Memory"
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-muted)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
          >
            <BookOpen className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={() => setSelectedNav(selectedNav === "settings" ? "workspace" : "settings")}
            aria-label="Settings"
            aria-current={selectedNav === "settings" ? "page" : undefined}
            title="Harness Settings"
            className={cn(
              "flex h-7 w-7 items-center justify-center rounded-lg transition-colors cursor-pointer",
              selectedNav === "settings"
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "text-[var(--text-muted)] hover:bg-[var(--surface-elevated)] hover:text-[var(--text)]",
            )}
          >
            <Settings className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={cycleTheme}
            aria-label={`Theme: ${preference}. Click to switch`}
            title={`Theme: ${preference}`}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-muted)] transition-colors hover:bg-[var(--surface-elevated)] hover:text-[var(--text)] cursor-pointer"
          >
            <ThemeIcon className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </footer>
    </aside>
  );
});
