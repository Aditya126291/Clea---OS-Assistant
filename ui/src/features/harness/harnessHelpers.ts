import type { HarnessAdapterId, HarnessAdapterInfo, HarnessAttachment } from "@/protocol/types";

export const ADAPTER_LABELS: Record<HarnessAdapterId, string> = {
  clea_local: "Clea Local",
  antigravity: "Antigravity",
  antigravity_ssh: "Antigravity (SSH)",
  claude_code: "Claude Code",
  codex: "Codex",
  gemini_cli: "Gemini CLI",
  opencode: "OpenCode",
};

export const FALLBACK_ADAPTERS: HarnessAdapterInfo[] = [
  {
    adapter: "clea_local",
    label: "Clea Local",
    command: "qwen3.5:4b",
    available: true,
    description: "Built-in local TaskPlanner with desktop, browser, and workspace tools.",
  },
  {
    adapter: "antigravity",
    label: "Antigravity",
    command: "agy",
    available: false,
    description: "Google Antigravity headless CLI.",
  },
  {
    adapter: "antigravity_ssh",
    label: "Antigravity (SSH)",
    command: "ssh",
    available: false,
    description: "Google Antigravity headless CLI over OpenSSH (~/.ssh/config).",
    ssh_hosts: [],
  },
  {
    adapter: "claude_code",
    label: "Claude Code",
    command: "claude",
    available: false,
    description: "Anthropic headless CLI coding agent.",
  },
  {
    adapter: "codex",
    label: "Codex",
    command: "codex",
    available: false,
    description: "OpenAI Codex CLI execution agent.",
  },
  {
    adapter: "gemini_cli",
    label: "Gemini CLI",
    command: "gemini",
    available: false,
    description: "Google Gemini CLI agent.",
  },
  {
    adapter: "opencode",
    label: "OpenCode",
    command: "opencode",
    available: false,
    description: "OpenCode headless CLI agent.",
  },
];

export function formatAdapterLabel(adapter: HarnessAdapterId | string | undefined): string {
  if (!adapter) return ADAPTER_LABELS.clea_local;
  return ADAPTER_LABELS[adapter as HarnessAdapterId] ?? adapter;
}

export function isSshWorkspaceUri(value: string | null | undefined): boolean {
  return parseSshWorkspaceUri(value ?? "") !== null;
}

export function parseSshWorkspaceUri(uri: string): { host: string; remotePath: string } | null {
  const trimmed = uri.trim();
  if (!/^ssh:\/\//i.test(trimmed)) return null;
  const rest = trimmed.slice("ssh://".length);
  if (!rest) return null;
  const slashIdx = rest.indexOf("/");
  if (slashIdx === -1) {
    const host = rest.trim();
    return host ? { host, remotePath: "" } : null;
  }
  const host = rest.slice(0, slashIdx).trim();
  if (!host) return null;
  const rawPath = rest.slice(slashIdx);
  if (!rawPath || rawPath === "/") {
    return { host, remotePath: "" };
  }
  const remotePath = rawPath.startsWith("/~/") || rawPath === "/~" ? rawPath.slice(1) : rawPath;
  return { host, remotePath };
}

export function formatSshWorkspaceUri(host: string, remotePath?: string): string {
  const trimmedHost = host
    .trim()
    .replace(/^ssh:\/\//i, "")
    .replace(/\/+$/, "");
  if (!trimmedHost) return "";
  const trimmedPath = (remotePath ?? "").trim();
  if (!trimmedPath || trimmedPath === "/") return `ssh://${trimmedHost}`;
  const normalizedPath = trimmedPath.startsWith("/") ? trimmedPath : `/${trimmedPath}`;
  return `ssh://${trimmedHost}${normalizedPath}`;
}

export function workspaceBasename(workspacePath: string | null | undefined): string | null {
  if (!workspacePath || !workspacePath.trim()) return null;
  const ssh = parseSshWorkspaceUri(workspacePath);
  if (ssh) {
    if (!ssh.remotePath) return ssh.host;
    const cleaned = ssh.remotePath.replace(/[\\/]+$/, "");
    const parts = cleaned.split(/[\\/]/).filter(Boolean);
    const base = parts[parts.length - 1];
    return base ? `${ssh.host}:${base}` : ssh.host;
  }
  const normalized = workspacePath.trim().replace(/[\\/]+$/, "");
  const parts = normalized.split(/[\\/]/);
  return parts[parts.length - 1] || normalized;
}

export function mergeAdaptersWithDefaults(reported: HarnessAdapterInfo[]): HarnessAdapterInfo[] {
  if (reported.length === 0) return FALLBACK_ADAPTERS;
  const byId = new Map(reported.map((a) => [a.adapter, a]));
  return FALLBACK_ADAPTERS.map((fallback) => byId.get(fallback.adapter) ?? fallback);
}

const MAX_INLINE_TEXT_PREVIEW_BYTES = 12 * 1024;
const TEXT_EXTENSION_RE =
  /\.(txt|md|markdown|json|yaml|yml|toml|ini|cfg|csv|ts|tsx|js|jsx|mjs|cjs|py|rs|go|java|c|cpp|h|hpp|cs|rb|php|sh|ps1|bat|cmd|css|scss|html|xml|sql|log)$/i;
const SENSITIVE_FILENAME_RE =
  /(^|[\\/])(\.env(\..+)?|id_rsa|id_ed25519|session_token|extension_bridge\.token|memory\.db)$/i;
const SENSITIVE_EXT_RE = /\.(pem|key|p12|pfx|jks)$/i;

function isSensitiveFileName(name: string): boolean {
  return SENSITIVE_FILENAME_RE.test(name) || SENSITIVE_EXT_RE.test(name);
}

export async function readBrowserFilesToAttachments(
  files: FileList | File[],
): Promise<HarnessAttachment[]> {
  const list = Array.from(files);
  const results: HarnessAttachment[] = [];
  for (const file of list) {
    if (isSensitiveFileName(file.name)) {
      continue;
    }
    const mime = file.type || "application/octet-stream";
    const isText =
      mime.startsWith("text/") || mime === "application/json" || TEXT_EXTENSION_RE.test(file.name);
    let contentPreview: string | undefined;
    if (isText && file.size <= MAX_INLINE_TEXT_PREVIEW_BYTES * 2) {
      try {
        const text = await file.text();
        contentPreview = text.slice(0, MAX_INLINE_TEXT_PREVIEW_BYTES);
      } catch {
        // Ignore unreadable preview; attach metadata only.
      }
    }
    results.push({
      name: file.name,
      mime_type: mime,
      size_bytes: file.size,
      ...(contentPreview !== undefined ? { content_preview: contentPreview } : {}),
    });
  }
  return results;
}

export async function pickAttachmentsForPrompt(): Promise<HarnessAttachment[] | null> {
  const picker = typeof window !== "undefined" ? window.cleaDesktop?.pickFiles : undefined;
  if (!picker) return null;
  const picked = await picker();
  return picked
    .filter((f) => !isSensitiveFileName(f.name))
    .map((f) => ({
      name: f.name,
      path: f.path,
      mime_type: f.mimeType || "text/plain",
      size_bytes: f.sizeBytes,
      ...(f.contentPreview !== undefined ? { content_preview: f.contentPreview } : {}),
    }));
}
