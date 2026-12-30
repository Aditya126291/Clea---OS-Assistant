import { FolderOpen, Paperclip, Play, X } from "lucide-react";
import { useMemo, useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import {
  resolveDefaultHarnessAdapter,
  useHarnessActiveProjectPath,
  useHarnessAdapters,
  useHarnessProjects,
  useHarnessStore,
} from "@/protocol/harnessStore";
import type {
  HarnessAdapterId,
  HarnessAttachment,
  HarnessModelRoute,
  HarnessPermissionMode,
} from "@/protocol/types";
import {
  formatSshWorkspaceUri,
  isSshWorkspaceUri,
  mergeAdaptersWithDefaults,
  parseSshWorkspaceUri,
  pickAttachmentsForPrompt,
  readBrowserFilesToAttachments,
} from "./harnessHelpers";

export interface NewAgentModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialWorkspacePath?: string | null;
  initialGoal?: string;
  initialAdapter?: HarnessAdapterId;
  initialAttachments?: HarnessAttachment[];
}

function NewAgentModalBody({
  onOpenChange,
  initialWorkspacePath,
  initialGoal,
  initialAdapter,
  initialAttachments,
}: Omit<NewAgentModalProps, "open">) {
  const reportedAdapters = useHarnessAdapters();
  const projects = useHarnessProjects();
  const activeProjectPath = useHarnessActiveProjectPath();
  const draft = useHarnessStore((s) => s.draft);
  const draftAdapterExplicit = useHarnessStore((s) => s.draftAdapterExplicit);
  const creatingRun = useHarnessStore((s) => s.creatingRun);
  const createRun = useHarnessStore((s) => s.createRun);
  const setSelectedNav = useHarnessStore((s) => s.setSelectedNav);
  const setFocusedRunId = useHarnessStore((s) => s.setFocusedRunId);

  const adapters = useMemo(() => mergeAdaptersWithDefaults(reportedAdapters), [reportedAdapters]);
  const sshHosts = useMemo(
    () => adapters.find((a) => a.adapter === "antigravity_ssh")?.ssh_hosts ?? [],
    [adapters],
  );
  const sshProjects = useMemo(
    () => projects.filter((proj) => isSshWorkspaceUri(proj.path)),
    [projects],
  );
  const initialWs = initialWorkspacePath ?? activeProjectPath ?? draft.workspacePath ?? "";
  const initialParsedSsh = useMemo(() => parseSshWorkspaceUri(initialWs), [initialWs]);

  const defaultAdapter = useMemo(() => resolveDefaultHarnessAdapter(adapters), [adapters]);
  const [selectedAdapter, setSelectedAdapter] = useState<HarnessAdapterId | null>(
    initialAdapter ?? (draftAdapterExplicit ? draft.adapter : null),
  );
  const adapter = selectedAdapter ?? defaultAdapter;
  const [workspacePath, setWorkspacePath] = useState(initialParsedSsh ? "" : initialWs);
  const [sshHost, setSshHost] = useState(() => initialParsedSsh?.host ?? sshHosts[0]?.alias ?? "");
  const [customHostMode, setCustomHostMode] = useState(() =>
    Boolean(
      initialParsedSsh?.host &&
      sshHosts.length > 0 &&
      !sshHosts.some((host) => host.alias === initialParsedSsh.host),
    ),
  );
  const [remotePath, setRemotePath] = useState(() => initialParsedSsh?.remotePath ?? "");
  const [agentName, setAgentName] = useState("");
  const [goal, setGoal] = useState(initialGoal !== undefined ? initialGoal : draft.goal);
  const [permissionMode, setPermissionMode] = useState<HarnessPermissionMode>(draft.permissionMode);
  const [modelRoute, setModelRoute] = useState<HarnessModelRoute>(draft.modelRoute);
  const [attachments, setAttachments] = useState<HarnessAttachment[]>(initialAttachments ?? []);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const isSshAdapter = adapter === "antigravity_ssh";
  const showCustomHostInput =
    sshHosts.length === 0 ||
    customHostMode ||
    (Boolean(sshHost) && !sshHosts.some((host) => host.alias === sshHost));
  const effectiveSshHost = sshHost.trim();

  const handleBrowseFolder = async () => {
    const picker = typeof window !== "undefined" ? window.cleaDesktop?.pickFolder : undefined;
    if (!picker) return;
    const picked = await picker();
    if (picked && picked.trim()) {
      setWorkspacePath(picked.trim());
    }
  };

  const handleAttachClick = async () => {
    const picked = await pickAttachmentsForPrompt();
    if (picked !== null) {
      if (picked.length > 0) setAttachments((prev) => [...prev, ...picked]);
      return;
    }
    fileInputRef.current?.click();
  };

  const handleFileChange = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) {
      const next = await readBrowserFilesToAttachments(files);
      setAttachments((prev) => [...prev, ...next]);
    }
    e.target.value = "";
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmedGoal = goal.trim();
    if (!trimmedGoal || creatingRun) return;
    if (isSshAdapter && !effectiveSshHost) return;
    const trimmedRemotePath = remotePath.trim();
    const created = await createRun({
      goal: trimmedGoal,
      title: agentName.trim() || undefined,
      workspace_path: isSshAdapter
        ? formatSshWorkspaceUri(effectiveSshHost, trimmedRemotePath)
        : workspacePath.trim() || null,
      ...(isSshAdapter
        ? {
            ssh_host: effectiveSshHost,
            ...(trimmedRemotePath ? { remote_path: trimmedRemotePath } : {}),
          }
        : {}),
      adapter,
      permission_mode: permissionMode,
      model_route: modelRoute,
      attachments: attachments.length > 0 ? attachments : undefined,
    });
    if (created) {
      setSelectedNav("workspace");
      setFocusedRunId(null);
      onOpenChange(false);
    }
  };

  const canBrowseFolder = Boolean(typeof window !== "undefined" && window.cleaDesktop?.pickFolder);

  return (
    <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4 px-5 py-4">
      {/* CLI Adapter Selection */}
      <div className="space-y-1.5">
        <span className="block text-[11px] font-medium text-[var(--text-muted)]">
          Agent Runtime
        </span>
        <div
          role="radiogroup"
          aria-label="Select CLI adapter"
          className="grid grid-cols-2 gap-1.5 sm:grid-cols-3"
        >
          {adapters.map((item) => {
            const selected = adapter === item.adapter;
            const disabled = !item.available && item.adapter !== "clea_local";
            return (
              <button
                key={item.adapter}
                type="button"
                role="radio"
                aria-checked={selected}
                disabled={disabled}
                onClick={() => setSelectedAdapter(item.adapter)}
                title={
                  disabled
                    ? `Install "${item.command}" on PATH to use ${item.label}`
                    : item.description || item.label
                }
                className={cn(
                  "flex flex-col gap-0.5 rounded-md border px-2.5 py-2 text-left text-xs transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-45",
                  selected
                    ? "border-[var(--border-strong)] bg-[var(--surface-elevated)] text-[var(--text)]"
                    : "border-[var(--border)] bg-[var(--bg)] text-[var(--text-muted)] hover:border-[var(--border-strong)] hover:text-[var(--text)]",
                )}
              >
                <div className="flex items-center justify-between gap-1.5">
                  <span className="truncate font-medium">{item.label}</span>
                  <span
                    aria-label={item.available ? "Available" : "Unavailable"}
                    className={cn(
                      "h-1.5 w-1.5 shrink-0 rounded-full",
                      item.available ? "bg-[var(--success)]" : "bg-[var(--text-subtle)]",
                    )}
                  />
                </div>
                <span className="truncate font-mono text-[10px] text-[var(--text-subtle)]">
                  {item.available ? item.command : "Not installed"}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Workspace + Optional Agent Name */}
      {isSshAdapter ? (
        <div className="space-y-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <label
                htmlFor="new-agent-ssh-host"
                className="block text-[11px] font-medium text-[var(--text-muted)]"
              >
                SSH Host
              </label>
              {sshHosts.length > 0 && (
                <select
                  id="new-agent-ssh-host"
                  aria-label="SSH host"
                  value={showCustomHostInput ? "__custom__" : sshHost}
                  onChange={(e) => {
                    const value = e.target.value;
                    if (value === "__custom__") {
                      setCustomHostMode(true);
                      if (sshHosts.some((host) => host.alias === sshHost)) {
                        setSshHost("");
                      }
                    } else {
                      setCustomHostMode(false);
                      setSshHost(value);
                    }
                  }}
                  className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] px-2 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
                >
                  {sshHosts.map((host) => {
                    const target = `${host.user ? `${host.user}@` : ""}${host.hostname ?? ""}`;
                    return (
                      <option key={host.alias} value={host.alias}>
                        {target ? `${host.alias} (${target})` : host.alias}
                      </option>
                    );
                  })}
                  <option value="__custom__">Custom host…</option>
                </select>
              )}
              {showCustomHostInput && (
                <input
                  id={sshHosts.length === 0 ? "new-agent-ssh-host" : "new-agent-ssh-host-custom"}
                  type="text"
                  aria-label={sshHosts.length === 0 ? "SSH host" : "Custom SSH host"}
                  value={sshHost}
                  onChange={(e) => setSshHost(e.target.value)}
                  placeholder="SSH host alias from ~/.ssh/config"
                  className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 font-mono text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
                />
              )}
              {!effectiveSshHost && (
                <p className="text-[10px] text-[var(--text-subtle)]">
                  Select or enter an SSH host alias to launch over OpenSSH.
                </p>
              )}
            </div>

            <div className="space-y-1">
              <label
                htmlFor="new-agent-remote-path"
                className="block text-[11px] font-medium text-[var(--text-muted)]"
              >
                Remote Path
              </label>
              <input
                id="new-agent-remote-path"
                type="text"
                aria-label="Remote workspace path"
                value={remotePath}
                onChange={(e) => setRemotePath(e.target.value)}
                placeholder="e.g. /home/user/project or ~/project"
                className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 font-mono text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
              />
            </div>
          </div>

          {sshProjects.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {sshProjects.slice(0, 4).map((proj) => {
                const parsed = parseSshWorkspaceUri(proj.path);
                if (!parsed) return null;
                const active =
                  effectiveSshHost === parsed.host && remotePath.trim() === parsed.remotePath;
                return (
                  <button
                    key={proj.project_id}
                    type="button"
                    onClick={() => {
                      setSshHost(parsed.host);
                      setCustomHostMode(
                        sshHosts.length > 0 && !sshHosts.some((host) => host.alias === parsed.host),
                      );
                      setRemotePath(parsed.remotePath);
                    }}
                    className={cn(
                      "rounded border px-1.5 py-0.5 text-[10px] transition-colors cursor-pointer",
                      active
                        ? "border-[var(--border-strong)] bg-[var(--surface-elevated)] text-[var(--text)]"
                        : "border-[var(--border)] bg-[var(--bg)] text-[var(--text-subtle)] hover:text-[var(--text)]",
                    )}
                  >
                    {proj.name}
                  </button>
                );
              })}
            </div>
          )}

          <div className="space-y-1">
            <label
              htmlFor="new-agent-name"
              className="block text-[11px] font-medium text-[var(--text-muted)]"
            >
              Agent Name <span className="text-[var(--text-subtle)]">(optional)</span>
            </label>
            <input
              id="new-agent-name"
              type="text"
              value={agentName}
              onChange={(e) => setAgentName(e.target.value)}
              placeholder="e.g. Auth refactor, Test runner"
              className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
            />
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label
              htmlFor="new-agent-workspace"
              className="block text-[11px] font-medium text-[var(--text-muted)]"
            >
              Workspace Folder
            </label>
            <div className="flex items-center gap-1.5">
              <input
                id="new-agent-workspace"
                type="text"
                value={workspacePath}
                onChange={(e) => setWorkspacePath(e.target.value)}
                placeholder="Optional local directory…"
                className="h-8 min-w-0 flex-1 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 font-mono text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
              />
              {canBrowseFolder && (
                <Button
                  size="icon"
                  variant="outline"
                  onClick={() => void handleBrowseFolder()}
                  aria-label="Browse workspace folder"
                  title="Browse folder"
                  className="h-8 w-8 shrink-0"
                >
                  <FolderOpen className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
              )}
            </div>
            {projects.length > 0 && (
              <div className="flex flex-wrap gap-1 pt-0.5">
                {projects.slice(0, 4).map((proj) => (
                  <button
                    key={proj.project_id}
                    type="button"
                    onClick={() => setWorkspacePath(proj.path)}
                    className={cn(
                      "rounded border px-1.5 py-0.5 text-[10px] transition-colors cursor-pointer",
                      workspacePath === proj.path
                        ? "border-[var(--border-strong)] bg-[var(--surface-elevated)] text-[var(--text)]"
                        : "border-[var(--border)] bg-[var(--bg)] text-[var(--text-subtle)] hover:text-[var(--text)]",
                    )}
                  >
                    {proj.name}
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="space-y-1">
            <label
              htmlFor="new-agent-name"
              className="block text-[11px] font-medium text-[var(--text-muted)]"
            >
              Agent Name <span className="text-[var(--text-subtle)]">(optional)</span>
            </label>
            <input
              id="new-agent-name"
              type="text"
              value={agentName}
              onChange={(e) => setAgentName(e.target.value)}
              placeholder="e.g. Auth refactor, Test runner"
              className="h-8 w-full rounded-md border border-[var(--border)] bg-[var(--bg)] px-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
            />
          </div>
        </div>
      )}

      {/* Initial Prompt */}
      <div className="space-y-1">
        <label
          htmlFor="new-agent-goal"
          className="block text-[11px] font-medium text-[var(--text-muted)]"
        >
          Initial Prompt
        </label>
        <textarea
          id="new-agent-goal"
          rows={3}
          autoFocus
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          onKeyDown={(e) => {
            if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
              e.preventDefault();
              void handleSubmit(e);
            }
          }}
          placeholder="Describe the task this agent should execute…"
          className="w-full resize-none rounded-md border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs text-[var(--text)] placeholder:text-[var(--text-subtle)] focus:border-[var(--border-strong)] focus:outline-none"
        />
      </div>

      {/* Attachments */}
      <div className="space-y-1.5">
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => void handleFileChange(e)}
          aria-hidden="true"
          tabIndex={-1}
        />
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant="outline"
            onClick={() => void handleAttachClick()}
            className="h-7 gap-1.5 px-2 text-xs"
          >
            <Paperclip className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Attach files</span>
          </Button>
          {attachments.map((att, idx) => (
            <span
              key={`${att.name}-${idx}`}
              className="inline-flex max-w-[180px] items-center gap-1 rounded border border-[var(--border)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-muted)]"
            >
              <span className="truncate font-mono">{att.name}</span>
              <button
                type="button"
                aria-label={`Remove attachment ${att.name}`}
                onClick={() => setAttachments((prev) => prev.filter((_, i) => i !== idx))}
                className="text-[var(--text-subtle)] hover:text-[var(--danger)] cursor-pointer"
              >
                <X className="h-3 w-3" aria-hidden="true" />
              </button>
            </span>
          ))}
        </div>
      </div>

      {/* Footer: Policy + Submit */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-3">
        <div className="flex items-center gap-2">
          <select
            aria-label="New agent permission mode"
            value={permissionMode}
            onChange={(e) => setPermissionMode(e.target.value as HarnessPermissionMode)}
            className="h-7.5 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="supervised">Supervised</option>
            <option value="auto_workspace_edits">Auto Edits</option>
            <option value="auto_safe">Auto Safe</option>
            <option value="full_access">Full Access</option>
          </select>
          <select
            aria-label="New agent model route"
            value={modelRoute}
            onChange={(e) => setModelRoute(e.target.value as HarnessModelRoute)}
            className="h-7.5 rounded-md border border-[var(--border)] bg-[var(--bg)] px-2 text-xs text-[var(--text)] focus:border-[var(--border-strong)] focus:outline-none"
          >
            <option value="local_only">Local</option>
            <option value="auto">Auto</option>
            <option value="cloud">Cloud</option>
          </select>
        </div>

        <div className="flex items-center gap-2">
          <Button size="sm" variant="ghost" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button
            type="submit"
            size="sm"
            disabled={!goal.trim() || creatingRun || (isSshAdapter && !effectiveSshHost)}
            className="gap-1.5"
          >
            <Play className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{creatingRun ? "Launching…" : "Launch Agent"}</span>
          </Button>
        </div>
      </div>
    </form>
  );
}

export function NewAgentModal({
  open,
  onOpenChange,
  initialWorkspacePath,
  initialGoal,
  initialAdapter,
  initialAttachments,
}: NewAgentModalProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        aria-label="Spawn new agent"
        data-testid="new-agent-modal"
        className="max-w-xl overflow-hidden p-0"
      >
        <div className="flex items-center justify-between border-b border-[var(--border)] px-5 py-3.5">
          <div>
            <DialogTitle className="text-sm font-semibold text-[var(--text)]">
              New Agent
            </DialogTitle>
            <DialogDescription className="mt-0.5 text-xs text-[var(--text-subtle)]">
              Launch a headless CLI coding agent or local Clea planner in a workspace.
            </DialogDescription>
          </div>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => onOpenChange(false)}
            aria-label="Close new agent modal"
            className="h-7 w-7"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>

        {open && (
          <NewAgentModalBody
            onOpenChange={onOpenChange}
            initialWorkspacePath={initialWorkspacePath}
            initialGoal={initialGoal}
            initialAdapter={initialAdapter}
            initialAttachments={initialAttachments}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}
