import {
  Check,
  ExternalLink,
  Folder,
  FolderPlus,
  PanelRight,
  Play,
  RefreshCw,
  Square,
  Terminal,
  Trash2,
  Wrench,
} from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  isTerminalHarnessStatus,
  useHarnessActiveProjectPath,
  useHarnessAdapters,
  useHarnessProjects,
  useHarnessRunOrder,
  useHarnessSearchQuery,
  useHarnessSelectedNav,
  useHarnessStore,
} from "@/protocol/harnessStore";
import { useCleaStore } from "@/protocol/store";
import type {
  HarnessAdapterId,
  HarnessInteractionMode,
  HarnessModelRoute,
  HarnessPermissionMode,
} from "@/protocol/types";
import { formatAdapterLabel, mergeAdaptersWithDefaults, workspaceBasename } from "./harnessHelpers";
import type { InspectorTab } from "./InspectorPanel";

interface WorkflowTemplate {
  id: string;
  name: string;
  description: string;
  goal: string;
}

const WORKFLOW_TEMPLATES: WorkflowTemplate[] = [
  {
    id: "repo-audit",
    name: "Repository Health Audit",
    description: "Inspect git status, test suite health, and open TODOs in the active workspace.",
    goal: "Audit the workspace: check git status, recent commits, test suite health, and report concrete issues or regressions.",
  },
  {
    id: "test-and-fix",
    name: "Run Tests & Fix Failures",
    description:
      "Execute the project test suite, diagnose failing assertions, and apply minimal fixes.",
    goal: "Run the workspace test suite, identify any failing tests, implement minimal targeted fixes, and re-verify until green.",
  },
  {
    id: "diff-review",
    name: "Review Current Diff",
    description: "Review unstaged and staged changes for bugs, edge cases, and security issues.",
    goal: "Inspect git diff in the current workspace and provide a concise code review covering correctness, regressions, and edge cases.",
  },
  {
    id: "release-notes",
    name: "Draft Release Notes",
    description: "Summarize recent commits into concise, user-facing release notes.",
    goal: "Inspect recent git history in the active workspace and draft clean, grouped release notes highlighting key changes.",
  },
];

export interface HarnessSubViewsProps {
  onOpenNewAgent: (prefill?: {
    workspacePath?: string | null;
    goal?: string;
    adapter?: HarnessAdapterId;
  }) => void;
  onFocusAgent: (runId: string) => void;
  onInspectAgent: (runId: string, tab?: InspectorTab) => void;
}

function ProjectsSubView({
  onOpenNewAgent,
}: {
  onOpenNewAgent: HarnessSubViewsProps["onOpenNewAgent"];
}) {
  const projects = useHarnessProjects();
  const activeProjectPath = useHarnessActiveProjectPath();
  const searchQuery = useHarnessSearchQuery();
  const addProject = useHarnessStore((s) => s.addProject);
  const removeProject = useHarnessStore((s) => s.removeProject);
  const setActiveProject = useHarnessStore((s) => s.setActiveProject);

  const [pathInput, setPathInput] = useState("");
  const [nameInput, setNameInput] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const query = searchQuery.trim().toLowerCase();
  const filtered = useMemo(
    () =>
      query
        ? projects.filter(
            (p) => p.name.toLowerCase().includes(query) || p.path.toLowerCase().includes(query),
          )
        : projects,
    [projects, query],
  );

  const handleBrowseAndAdd = async () => {
    const picker = typeof window !== "undefined" ? window.cleaDesktop?.pickFolder : undefined;
    if (!picker) return;
    const picked = await picker();
    if (picked && picked.trim()) {
      await addProject(picked.trim());
    }
  };

  const handleManualAdd = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = pathInput.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      const created = await addProject(trimmed, nameInput.trim() || undefined);
      if (created) {
        setPathInput("");
        setNameInput("");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const hasElectronPicker = Boolean(
    typeof window !== "undefined" && window.cleaDesktop?.pickFolder,
  );

  return (
    <div className="mx-auto max-w-4xl space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-[var(--text)]">Projects</h2>
          <p className="text-xs text-[var(--text-subtle)]">
            Manage local workspace directories available to agents and the Clea Commander.
          </p>
        </div>
        {hasElectronPicker && (
          <Button size="sm" onClick={() => void handleBrowseAndAdd()} className="gap-1.5">
            <FolderPlus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Add Folder</span>
          </Button>
        )}
      </div>

      <form
        onSubmit={(e) => void handleManualAdd(e)}
        className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] p-3"
      >
        <input
          type="text"
          value={pathInput}
          onChange={(e) => setPathInput(e.target.value)}
          placeholder="Local folder path or ssh://host/path…"
          aria-label="New project path"
          className="h-8 min-w-[220px] flex-1 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 font-mono text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
        />
        <input
          type="text"
          value={nameInput}
          onChange={(e) => setNameInput(e.target.value)}
          placeholder="Display name (optional)"
          aria-label="New project name"
          className="h-8 w-44 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
        />
        <Button size="sm" type="submit" disabled={!pathInput.trim() || submitting}>
          Add Project
        </Button>
      </form>

      {filtered.length === 0 ? (
        <div className="rounded-lg border border-dashed border-[var(--border)] px-6 py-10 text-center text-xs text-[var(--text-subtle)]">
          {projects.length === 0
            ? "No projects configured yet. Add a local folder to launch workspace-scoped agents."
            : "No projects match your search."}
        </div>
      ) : (
        <div className="divide-y divide-[var(--border)] rounded-2xl border border-[var(--border)] bg-[var(--surface)]">
          {filtered.map((project) => {
            const isActive = activeProjectPath === project.path;
            return (
              <div
                key={project.project_id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
              >
                <div className="flex min-w-0 items-center gap-2.5">
                  <Folder
                    className="h-4 w-4 shrink-0 text-[var(--text-muted)]"
                    aria-hidden="true"
                  />
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="truncate text-xs font-medium text-[var(--text)]">
                        {project.name}
                      </span>
                      {isActive && <Badge variant="success">Active</Badge>}
                    </div>
                    <div className="truncate font-mono text-[11px] text-[var(--text-subtle)]">
                      {project.path}
                    </div>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  {!isActive && (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => setActiveProject(project.path)}
                      className="h-7 gap-1 px-2 text-xs"
                    >
                      <Check className="h-3 w-3" aria-hidden="true" />
                      <span>Set Active</span>
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      setActiveProject(project.path);
                      onOpenNewAgent({ workspacePath: project.path });
                    }}
                    className="h-7 gap-1 px-2 text-xs"
                  >
                    <Play className="h-3 w-3" aria-hidden="true" />
                    <span>New Agent</span>
                  </Button>
                  <Button
                    size="icon"
                    variant="ghost"
                    onClick={() => void removeProject(project.project_id)}
                    aria-label={`Delete project ${project.name}`}
                    className="h-7 w-7 text-[var(--text-subtle)] hover:text-[var(--danger)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function AgentsSubView({ onOpenNewAgent, onFocusAgent, onInspectAgent }: HarnessSubViewsProps) {
  const reportedAdapters = useHarnessAdapters();
  const adaptersLoading = useHarnessStore((s) => s.adaptersLoading);
  const loadAdapters = useHarnessStore((s) => s.loadAdapters);
  const runOrder = useHarnessRunOrder();
  const runsById = useHarnessStore((s) => s.runsById);
  const cancelRun = useHarnessStore((s) => s.cancelRun);
  const deleteRun = useHarnessStore((s) => s.deleteRun);
  const searchQuery = useHarnessSearchQuery();

  const adapters = useMemo(() => mergeAdaptersWithDefaults(reportedAdapters), [reportedAdapters]);
  const query = searchQuery.trim().toLowerCase();

  const runs = useMemo(() => {
    const list = runOrder
      .map((id) => runsById[id])
      .filter((r): r is NonNullable<typeof r> => Boolean(r));
    if (!query) return list;
    return list.filter(
      (r) =>
        (r.title || "").toLowerCase().includes(query) ||
        (r.goal || "").toLowerCase().includes(query) ||
        (r.adapter || "").toLowerCase().includes(query) ||
        (r.workspace_path || "").toLowerCase().includes(query),
    );
  }, [runOrder, runsById, query]);

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      {/* Installed CLI Adapters */}
      <section className="space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-[var(--text)]">CLI Runtimes</h2>
            <p className="text-xs text-[var(--text-subtle)]">
              Headless CLI adapters detected on PATH plus Clea&apos;s built-in local planner.
            </p>
          </div>
          <Button
            size="sm"
            variant="outline"
            disabled={adaptersLoading}
            onClick={() => void loadAdapters()}
            className="h-7 gap-1.5 px-2.5 text-xs"
          >
            <RefreshCw
              className={cn("h-3 w-3", adaptersLoading && "animate-spin")}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
        </div>

        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
          {adapters.map((item) => (
            <div
              key={item.adapter}
              className="flex flex-col justify-between gap-2.5 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-4"
            >
              <div className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Terminal className="h-3.5 w-3.5 text-[var(--text-muted)]" aria-hidden="true" />
                    <span className="text-xs font-semibold text-[var(--text)]">{item.label}</span>
                  </div>
                  <Badge variant={item.available ? "success" : "neutral"}>
                    {item.available ? "Ready" : "Not found"}
                  </Badge>
                </div>
                <div className="font-mono text-[11px] text-[var(--text-subtle)]">
                  {item.command}
                  {item.version ? ` · ${item.version}` : ""}
                </div>
                {item.description && (
                  <p className="text-[11px] text-[var(--text-muted)]">{item.description}</p>
                )}
              </div>
              <div className="flex justify-end">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={!item.available && item.adapter !== "clea_local"}
                  onClick={() => onOpenNewAgent({ adapter: item.adapter })}
                  className="h-6.5 gap-1 px-2 text-[11px]"
                >
                  <Play className="h-3 w-3" aria-hidden="true" />
                  <span>Spawn</span>
                </Button>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* Run History Table */}
      <section className="space-y-2.5">
        <div className="flex items-center justify-between">
          <h2 className="text-sm font-semibold text-[var(--text)]">Run History ({runs.length})</h2>
        </div>

        {runs.length === 0 ? (
          <div className="rounded-lg border border-dashed border-[var(--border)] px-6 py-8 text-center text-xs text-[var(--text-subtle)]">
            No agent runs recorded yet.
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-[var(--border)] bg-[var(--surface)]">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-[var(--border)] bg-[var(--bg-subtle)] text-[10px] font-semibold uppercase tracking-wider text-[var(--text-subtle)]">
                  <th className="px-3 py-2">Agent</th>
                  <th className="px-3 py-2">Runtime</th>
                  <th className="px-3 py-2">Workspace</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {runs.map((run) => {
                  const terminal = isTerminalHarnessStatus(run.status);
                  return (
                    <tr key={run.run_id} className="hover:bg-[var(--bg-subtle)]/50">
                      <td className="max-w-[240px] truncate px-3 py-2 font-medium text-[var(--text)]">
                        {run.title || run.goal || run.run_id}
                      </td>
                      <td className="px-3 py-2 font-mono text-[11px] text-[var(--text-muted)]">
                        {formatAdapterLabel(run.adapter)}
                      </td>
                      <td className="max-w-[160px] truncate px-3 py-2 font-mono text-[11px] text-[var(--text-subtle)]">
                        {workspaceBasename(run.workspace_path) ?? "—"}
                      </td>
                      <td className="px-3 py-2">
                        <Badge
                          variant={
                            run.status === "succeeded"
                              ? "success"
                              : run.status === "failed"
                                ? "danger"
                                : run.status === "awaiting_approval" || run.status === "paused"
                                  ? "warning"
                                  : "neutral"
                          }
                        >
                          {run.status ?? "queued"}
                        </Badge>
                      </td>
                      <td className="px-3 py-2 text-right">
                        <div className="inline-flex items-center gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => onFocusAgent(run.run_id)}
                            className="h-6 px-2 text-[11px]"
                          >
                            Focus
                          </Button>
                          <Button
                            size="icon"
                            variant="ghost"
                            onClick={() => onInspectAgent(run.run_id)}
                            aria-label={`Inspect ${run.title || run.run_id}`}
                            className="h-6 w-6"
                          >
                            <PanelRight className="h-3 w-3" aria-hidden="true" />
                          </Button>
                          {!terminal && (
                            <Button
                              size="icon"
                              variant="ghost"
                              onClick={() => void cancelRun(run.run_id)}
                              aria-label={`Stop ${run.title || run.run_id}`}
                              className="h-6 w-6 hover:text-[var(--danger)]"
                            >
                              <Square className="h-3 w-3 fill-current" aria-hidden="true" />
                            </Button>
                          )}
                          <Button
                            size="icon"
                            variant="ghost"
                            onClick={() => void deleteRun(run.run_id)}
                            aria-label={`Remove ${run.title || run.run_id}`}
                            title={terminal ? "Remove run" : "Stop and remove run"}
                            className="h-6 w-6 text-[var(--text-muted)] hover:text-[var(--danger)]"
                          >
                            <Trash2 className="h-3 w-3" aria-hidden="true" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function WorkflowsSubView({
  onOpenNewAgent,
}: {
  onOpenNewAgent: HarnessSubViewsProps["onOpenNewAgent"];
}) {
  const activeProjectPath = useHarnessActiveProjectPath();
  const searchQuery = useHarnessSearchQuery();
  const query = searchQuery.trim().toLowerCase();

  const templates = useMemo(
    () =>
      query
        ? WORKFLOW_TEMPLATES.filter(
            (t) =>
              t.name.toLowerCase().includes(query) || t.description.toLowerCase().includes(query),
          )
        : WORKFLOW_TEMPLATES,
    [query],
  );

  return (
    <div className="mx-auto max-w-4xl space-y-4">
      <div>
        <h2 className="text-sm font-semibold text-[var(--text)]">Workflows</h2>
        <p className="text-xs text-[var(--text-subtle)]">
          Reusable task templates that launch a real agent run on your selected workspace.
        </p>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {templates.map((tpl) => (
          <div
            key={tpl.id}
            className="flex flex-col justify-between gap-3 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-4"
          >
            <div className="space-y-1">
              <h3 className="text-xs font-semibold text-[var(--text)]">{tpl.name}</h3>
              <p className="text-xs leading-relaxed text-[var(--text-muted)]">{tpl.description}</p>
            </div>
            <div className="flex items-center justify-between gap-2 pt-1">
              <span className="truncate font-mono text-[10px] text-[var(--text-subtle)]">
                {workspaceBasename(activeProjectPath) ?? "No active project"}
              </span>
              <Button
                size="sm"
                variant="outline"
                onClick={() =>
                  onOpenNewAgent({
                    workspacePath: activeProjectPath,
                    goal: tpl.goal,
                  })
                }
                className="h-7 gap-1 px-2.5 text-xs"
              >
                <Play className="h-3 w-3" aria-hidden="true" />
                <span>Launch</span>
              </Button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function ToolsSubView() {
  const settings = useCleaStore((s) => s.settings);
  const settingsLoading = useCleaStore((s) => s.settingsLoading);
  const loadSettings = useCleaStore((s) => s.loadSettings);
  const searchQuery = useHarnessSearchQuery();

  useEffect(() => {
    if (!settings) {
      void loadSettings();
    }
  }, [settings, loadSettings]);

  const query = searchQuery.trim().toLowerCase();
  const tools = useMemo(() => {
    const list = settings?.tools ?? [];
    if (!query) return list;
    return list.filter(
      (t) => t.name.toLowerCase().includes(query) || t.description.toLowerCase().includes(query),
    );
  }, [settings?.tools, query]);

  return (
    <div className="mx-auto max-w-4xl space-y-4">
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-[var(--text)]">Tools &amp; Capabilities</h2>
          <p className="text-xs text-[var(--text-subtle)]">
            Live daemon tools and MCP endpoints governed by Clea&apos;s risk policy tiers.
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={settingsLoading}
          onClick={() => void loadSettings()}
          className="h-7 gap-1.5 px-2.5 text-xs"
        >
          <RefreshCw
            className={cn("h-3 w-3", settingsLoading && "animate-spin")}
            aria-hidden="true"
          />
          <span>Refresh</span>
        </Button>
      </div>

      {tools.length === 0 ? (
        <div className="rounded-lg border border-dashed border-[var(--border)] px-6 py-10 text-center text-xs text-[var(--text-subtle)]">
          <Wrench className="mx-auto mb-2 h-4 w-4 opacity-60" aria-hidden="true" />
          <p>{settings ? "No matching tools found." : "Loading registered tools…"}</p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {tools.map((tool) => (
            <div
              key={tool.name}
              className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3.5 py-2.5 text-xs"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="truncate font-mono font-medium text-[var(--text)]">
                  {tool.name}
                </span>
                <Badge
                  variant={
                    tool.risk_level === "destructive"
                      ? "danger"
                      : tool.risk_level === "reversible"
                        ? "warning"
                        : "neutral"
                  }
                >
                  {tool.risk_level}
                </Badge>
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-[var(--text-muted)]">
                {tool.description}
              </p>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function HarnessSettingsSubView() {
  const draft = useHarnessStore((s) => s.draft);
  const setDraft = useHarnessStore((s) => s.setDraft);
  const reportedAdapters = useHarnessAdapters();
  const setActiveView = useCleaStore((s) => s.setActiveView);

  const adapters = useMemo(() => mergeAdaptersWithDefaults(reportedAdapters), [reportedAdapters]);

  return (
    <div className="mx-auto max-w-2xl space-y-5">
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-[var(--text)]">Harness Defaults</h2>
          <p className="text-xs text-[var(--text-subtle)]">
            Default runtime, routing, and permission policy applied to newly launched agents.
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={() => setActiveView("settings")}
          className="h-7 gap-1.5 px-2.5 text-xs"
        >
          <span>Clea Settings</span>
          <ExternalLink className="h-3 w-3" aria-hidden="true" />
        </Button>
      </div>

      <div className="divide-y divide-[var(--border)] rounded-2xl border border-[var(--border)] bg-[var(--surface)] text-xs">
        <div className="flex items-center justify-between gap-4 px-4 py-3">
          <div>
            <div className="font-medium text-[var(--text)]">Default Agent Runtime</div>
            <div className="text-[11px] text-[var(--text-subtle)]">
              Pre-selected adapter when opening New Agent.
            </div>
          </div>
          <select
            aria-label="Default CLI adapter"
            value={draft.adapter}
            onChange={(e) => setDraft({ adapter: e.target.value as HarnessAdapterId })}
            className="h-8 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            {adapters.map((item) => (
              <option
                key={item.adapter}
                value={item.adapter}
                disabled={!item.available && item.adapter !== "clea_local"}
              >
                {item.label}
                {!item.available && item.adapter !== "clea_local" ? " (not found)" : ""}
              </option>
            ))}
          </select>
        </div>

        <div className="flex items-center justify-between gap-4 px-4 py-3">
          <div>
            <div className="font-medium text-[var(--text)]">Default Model Route</div>
            <div className="text-[11px] text-[var(--text-subtle)]">
              Local-first qwen3.5:4b planning vs automatic or cloud routing.
            </div>
          </div>
          <select
            aria-label="Default model route"
            value={draft.modelRoute}
            onChange={(e) => setDraft({ modelRoute: e.target.value as HarnessModelRoute })}
            className="h-8 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="local_only">Local Only</option>
            <option value="auto">Auto</option>
            <option value="cloud">Cloud</option>
          </select>
        </div>

        <div className="flex items-center justify-between gap-4 px-4 py-3">
          <div>
            <div className="font-medium text-[var(--text)]">Default Permission Policy</div>
            <div className="text-[11px] text-[var(--text-subtle)]">
              Controls whether mutating actions require inline approval.
            </div>
          </div>
          <select
            aria-label="Default permission policy"
            value={draft.permissionMode}
            onChange={(e) => setDraft({ permissionMode: e.target.value as HarnessPermissionMode })}
            className="h-8 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="supervised">Supervised</option>
            <option value="auto_workspace_edits">Auto Workspace Edits</option>
            <option value="auto_safe">Auto Safe</option>
            <option value="full_access">Full Access</option>
          </select>
        </div>

        <div className="flex items-center justify-between gap-4 px-4 py-3">
          <div>
            <div className="font-medium text-[var(--text)]">Default Interaction Mode</div>
            <div className="text-[11px] text-[var(--text-subtle)]">
              Execute immediately or propose a read-only plan first.
            </div>
          </div>
          <select
            aria-label="Default interaction mode"
            value={draft.interactionMode}
            onChange={(e) =>
              setDraft({ interactionMode: e.target.value as HarnessInteractionMode })
            }
            className="h-8 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="execute">Execute</option>
            <option value="plan">Plan First</option>
          </select>
        </div>

        <div className="flex items-center justify-between gap-4 px-4 py-3">
          <div>
            <div className="font-medium text-[var(--text)]">Default Max Steps</div>
            <div className="text-[11px] text-[var(--text-subtle)]">
              Clea Local step budget (default 35; external CLIs are unlimited)
            </div>
          </div>
          <input
            type="number"
            min={4}
            max={200}
            aria-label="Default max steps"
            value={draft.maxSteps}
            onChange={(e) => {
              const parsed = Number(e.target.value);
              if (Number.isFinite(parsed)) {
                setDraft({ maxSteps: Math.max(4, Math.min(200, Math.round(parsed))) });
              }
            }}
            className="h-8 w-20 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-right font-mono text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          />
        </div>
      </div>
    </div>
  );
}

export function HarnessSubViews({
  onOpenNewAgent,
  onFocusAgent,
  onInspectAgent,
}: HarnessSubViewsProps) {
  const selectedNav = useHarnessSelectedNav();

  return (
    <div
      data-testid={`harness-subview-${selectedNav}`}
      className="min-h-0 flex-1 overflow-y-auto px-5 py-5"
    >
      {selectedNav === "projects" && <ProjectsSubView onOpenNewAgent={onOpenNewAgent} />}
      {selectedNav === "agents" && (
        <AgentsSubView
          onOpenNewAgent={onOpenNewAgent}
          onFocusAgent={onFocusAgent}
          onInspectAgent={onInspectAgent}
        />
      )}
      {selectedNav === "workflows" && <WorkflowsSubView onOpenNewAgent={onOpenNewAgent} />}
      {selectedNav === "tools" && <ToolsSubView />}
      {selectedNav === "settings" && <HarnessSettingsSubView />}
    </div>
  );
}
