import type { HarnessAdapterId, HarnessAdapterInfo, HarnessAttachment } from "@/protocol/types";

export const ADAPTER_LABELS: Record<HarnessAdapterId, string> = {
  clea_local: "Clea Local",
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

export function workspaceBasename(workspacePath: string | null | undefined): string | null {
  if (!workspacePath || !workspacePath.trim()) return null;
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
