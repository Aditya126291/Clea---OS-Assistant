import {
  Activity,
  ArrowLeft,
  BookOpen,
  Folder,
  GitBranch,
  Layers,
  LayoutGrid,
  Plus,
  SlidersHorizontal,
  Terminal,
  Wrench,
  X,
} from "lucide-react";
import { memo, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  useHarnessActiveProjectPath,
  useHarnessProjects,
  useHarnessSelectedNav,
  useHarnessStore,
  type HarnessNavSection,
} from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type { VoiceState } from "@/protocol/types";

const NAV_ITEMS: Array<{
  id: HarnessNavSection;
  label: string;
  icon: typeof LayoutGrid;
}> = [
  { id: "workspace", label: "Workspace", icon: LayoutGrid },
  { id: "projects", label: "Projects", icon: Folder },
  { id: "agents", label: "Agents", icon: Terminal },
  { id: "workflows", label: "Workflows", icon: GitBranch },
  { id: "tools", label: "Tools", icon: Wrench },
  { id: "settings", label: "Settings", icon: SlidersHorizontal },
];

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
      return "Voice ready";
  }
}

export const HarnessSidebar = memo(function HarnessSidebar() {
  const selectedNav = useHarnessSelectedNav();
  const projects = useHarnessProjects();
  const activeProjectPath = useHarnessActiveProjectPath();
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setActiveProject = useHarnessStore((s) => s.setActiveProject);
  const addProject = useHarnessStore((s) => s.addProject);
  const removeProject = useHarnessStore((s) => s.removeProject);

  const connectionState = useCleaStore((s) => s.connectionState);
  const voiceState = useCleaStore((s) => s.voiceState);
  const setActiveView = useCleaStore((s) => s.setActiveView);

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
      className="flex h-full w-[228px] shrink-0 flex-col border-r border-[var(--border)] bg-[var(--bg-subtle)]"
    >
      {/* Top Mode Header + Back to Chat */}
      <div className="shrink-0 space-y-2 border-b border-[var(--border)] px-3 py-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md border border-[var(--border-strong)] bg-[var(--surface)]">
              <Layers className="h-3.5 w-3.5 text-[var(--text)]" aria-hidden="true" />
            </span>
            <span className="truncate text-sm font-semibold tracking-tight text-[var(--text)]">
              Clea Harness
            </span>
          </div>
        </div>

        <Button
          size="sm"
          variant="outline"
          onClick={() => setActiveView("chat")}
          className="h-7.5 w-full justify-start gap-1.5 border-[var(--border)] bg-[var(--surface)] text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
        >
          <ArrowLeft className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>Back to Chat</span>
        </Button>
      </div>

      {/* Primary Harness Navigation */}
      <nav aria-label="Harness sections" className="shrink-0 space-y-0.5 px-2.5 py-2.5">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = selectedNav === item.id;
          return (
            <button
              key={item.id}
              type="button"
              aria-current={active ? "page" : undefined}
              onClick={() => setSelectedNav(item.id)}
              className={cn(
                "flex w-full items-center gap-2.5 rounded-md border px-2.5 py-1.5 text-left text-xs transition-colors cursor-pointer",
                active
                  ? "border-[var(--border)] bg-[var(--surface)] font-medium text-[var(--text)]"
                  : "border-transparent text-[var(--text-muted)] hover:bg-[var(--surface)]/60 hover:text-[var(--text)]",
              )}
            >
              <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{item.label}</span>
            </button>
          );
        })}
      </nav>

      {/* Persisted Local Projects */}
      <div className="min-h-0 flex-1 overflow-y-auto border-t border-[var(--border)] px-2.5 py-2.5">
        <div className="mb-1.5 flex items-center justify-between px-1">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
            Projects
          </span>
          <div className="flex items-center gap-0.5">
            {hasFolderPicker && (
              <button
                type="button"
                onClick={() => setAddingInline((prev) => !prev)}
                aria-label="Add SSH project"
                title="Add SSH project URI"
                className="rounded px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-subtle)] transition-colors hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
              >
                SSH
              </button>
            )}
            <button
              type="button"
              onClick={() => void handleAddProjectClick()}
              aria-label="Add project"
              title="Add project folder"
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-[var(--text-muted)] transition-colors hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
            >
              <Plus className="h-3 w-3" aria-hidden="true" />
              <span>Add Project</span>
            </button>
          </div>
        </div>

        {addingInline && (
          <form onSubmit={(e) => void handleInlineSubmit(e)} className="mb-2 space-y-1.5 px-1">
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
              placeholder="Local folder or ssh://host/path…"
              aria-label="Project folder or SSH URI"
              className="h-7 w-full rounded border border-[var(--border-strong)] bg-[var(--bg)] px-2 font-mono text-[11px] text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:outline-none"
            />
            <div className="flex items-center justify-end gap-1">
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setAddingInline(false);
                  setInlinePath("");
                }}
                className="h-6 px-2 text-[11px]"
              >
                Cancel
              </Button>
              <Button
                type="submit"
                size="sm"
                disabled={!inlinePath.trim() || submittingProject}
                className="h-6 px-2 text-[11px]"
              >
                Add
              </Button>
            </div>
          </form>
        )}

        {projects.length === 0 ? (
          <p className="px-1.5 py-2 text-[11px] text-[var(--text-subtle)]">
            No project folders added yet.
          </p>
        ) : (
          <ul aria-label="Local projects" className="space-y-0.5">
            {projects.map((project) => {
              const selected = activeProjectPath === project.path;
              return (
                <li
                  key={project.project_id}
                  className={cn(
                    "group flex items-center justify-between gap-1 rounded-md border px-2 py-1.5 text-xs transition-colors",
                    selected
                      ? "border-[var(--border-strong)] bg-[var(--surface)] text-[var(--text)]"
                      : "border-transparent text-[var(--text-muted)] hover:bg-[var(--surface)]/60 hover:text-[var(--text)]",
                  )}
                >
                  <button
                    type="button"
                    onClick={() => setActiveProject(project.path)}
                    title={project.path}
                    aria-pressed={selected}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
                  >
                    <span
                      aria-hidden="true"
                      className={cn(
                        "h-1.5 w-1.5 shrink-0 rounded-full",
                        selected ? "bg-[var(--success)]" : "bg-[var(--border-strong)]",
                      )}
                    />
                    <span className="truncate font-medium">{project.name}</span>
                  </button>
                  <button
                    type="button"
                    aria-label={`Remove project ${project.name}`}
                    title={`Remove ${project.name}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      void removeProject(project.project_id);
                    }}
                    className="shrink-0 rounded p-0.5 text-[var(--text-subtle)] opacity-0 transition-opacity hover:bg-[var(--bg-subtle)] hover:text-[var(--danger)] group-hover:opacity-100 focus:opacity-100 cursor-pointer"
                  >
                    <X className="h-3 w-3" aria-hidden="true" />
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* Compact Footer: Daemon + Voice Status + Memory/Activity Quick Jumps */}
      <footer className="flex shrink-0 items-center justify-between gap-1.5 border-t border-[var(--border)] px-2.5 py-2">
        <div
          data-testid="harness-sidebar-status"
          className="flex min-w-0 items-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-1 text-[10px] text-[var(--text-muted)]"
        >
          <span
            aria-hidden="true"
            className={cn(
              "h-1.5 w-1.5 shrink-0 rounded-full",
              isConnected ? "bg-[var(--success)]" : "bg-[var(--text-subtle)]",
            )}
          />
          <span className="truncate">
            {isConnected ? formatVoiceStatus(voiceState) : "Offline"}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <Button
            size="icon"
            variant="ghost"
            onClick={() => setActiveView("memory")}
            aria-label="Open Memory"
            title="Memory"
            className="h-7 w-7 text-[var(--text-muted)] hover:text-[var(--text)]"
          >
            <BookOpen className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => setActiveView("activity")}
            aria-label="Open Activity"
            title="Activity"
            className="h-7 w-7 text-[var(--text-muted)] hover:text-[var(--text)]"
          >
            <Activity className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      </footer>
    </aside>
  );
});
