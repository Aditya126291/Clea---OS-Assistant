import {
  FileCode,
  FileText,
  Image as ImageIcon,
  Paperclip,
  Terminal,
  Upload,
  X,
} from "lucide-react";
import {
  memo,
  useCallback,
  useImperativeHandle,
  useRef,
  useState,
  type ChangeEvent,
  type DragEvent,
  type Ref,
} from "react";
import { cn } from "@/lib/utils";
import type { ChatImageAttachment, HarnessAttachment } from "@/protocol/types";

export interface CommanderAttachment {
  id: string;
  attachment: HarnessAttachment;
  imageData?: ChatImageAttachment;
}

export interface AttachmentDropzoneHandle {
  openFilePicker: () => void;
  ingestFiles: (files: FileList | File[]) => Promise<void>;
}

export interface AttachmentDropzoneProps {
  ref?: Ref<AttachmentDropzoneHandle>;
  attachments: CommanderAttachment[];
  onAddAttachments: (items: CommanderAttachment[]) => void;
  onRemoveAttachment: (id: string) => void;
  compact: boolean;
  panelDragActive?: boolean;
  onSpawnWithAttachments?: () => void;
}

const MAX_ATTACHMENTS = 8;
const MAX_TEXT_PREVIEW_BYTES = 12 * 1024;
const MAX_IMAGE_BYTES = 12 * 1024 * 1024;

const ACCEPTED_INPUT_EXTENSIONS = [
  ".pdf",
  ".txt",
  ".md",
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".py",
  ".json",
  ".css",
  ".html",
  ".yml",
  ".yaml",
  ".toml",
  ".sh",
  ".ps1",
  ".sql",
  ".rs",
  ".go",
  ".java",
  ".c",
  ".cpp",
  ".h",
  ".hpp",
  ".xml",
  ".csv",
  ".log",
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
].join(",");

const IMAGE_EXT_RE = /\.(png|jpe?g|webp)$/i;
const PDF_EXT_RE = /\.pdf$/i;
const CODE_EXT_RE =
  /\.(ts|tsx|js|jsx|mjs|cjs|py|json|css|scss|html|htm|xml|yml|yaml|toml|sh|bash|ps1|sql|rs|go|java|kt|c|cc|cpp|h|hpp|cs|rb|php|swift|lua|r|diff|patch)$/i;
const TEXT_EXT_RE = /\.(txt|md|markdown|csv|log|ini|cfg|conf|gitignore|dockerfile)$/i;

const SENSITIVE_FILE_RE =
  /(^|[\\/])(\.env(\.(?!example$|sample$|template$)[^\\/]+)?|id_rsa(\.pub)?|id_ed25519(\.pub)?|session_token|extension_bridge\.token|memory\.db(-wal|-shm)?)$/i;
const SENSITIVE_EXT_RE = /\.(pem|key|p12|pfx|jks)$/i;

let attachmentSeq = 0;
function nextAttachmentId(): string {
  attachmentSeq += 1;
  return `att-${Date.now().toString(16)}-${attachmentSeq}`;
}

function isSensitiveFilename(name: string, path?: string | null): boolean {
  const target = path || name;
  return SENSITIVE_FILE_RE.test(target) || SENSITIVE_EXT_RE.test(name);
}

function inferMimeType(name: string, rawType: string): string {
  if (rawType && rawType !== "application/octet-stream") return rawType;
  const lower = name.toLowerCase();
  if (lower.endsWith(".pdf")) return "application/pdf";
  if (lower.endsWith(".png")) return "image/png";
  if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
  if (lower.endsWith(".webp")) return "image/webp";
  if (lower.endsWith(".json")) return "application/json";
  if (lower.endsWith(".md") || lower.endsWith(".markdown")) return "text/markdown";
  if (lower.endsWith(".ts") || lower.endsWith(".tsx")) return "text/typescript";
  if (lower.endsWith(".js") || lower.endsWith(".jsx") || lower.endsWith(".mjs")) {
    return "text/javascript";
  }
  if (lower.endsWith(".py")) return "text/x-python";
  if (lower.endsWith(".html") || lower.endsWith(".htm")) return "text/html";
  if (lower.endsWith(".css")) return "text/css";
  if (lower.endsWith(".csv")) return "text/csv";
  if (lower.endsWith(".xml")) return "application/xml";
  if (lower.endsWith(".yml") || lower.endsWith(".yaml")) return "text/yaml";
  return "text/plain";
}

function classifyFile(
  name: string,
  mimeType: string,
): "image" | "pdf" | "code" | "text" | "unsupported" {
  if (
    mimeType === "image/png" ||
    mimeType === "image/jpeg" ||
    mimeType === "image/webp" ||
    IMAGE_EXT_RE.test(name)
  ) {
    return "image";
  }
  if (mimeType === "application/pdf" || PDF_EXT_RE.test(name)) {
    return "pdf";
  }
  if (CODE_EXT_RE.test(name)) {
    return "code";
  }
  if (
    TEXT_EXT_RE.test(name) ||
    mimeType.startsWith("text/") ||
    mimeType === "application/json" ||
    mimeType === "application/xml"
  ) {
    return "text";
  }
  return "unsupported";
}

function formatFileSize(bytes?: number): string {
  if (!bytes || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function readBlobAsText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => reject(new Error("Failed to read file text"));
    reader.readAsText(blob, "utf-8");
  });
}

function readBlobAsDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => reject(new Error("Failed to read image data"));
    reader.readAsDataURL(blob);
  });
}

function probeImageDimensions(
  dataUrl: string,
): Promise<{ width: number | undefined; height: number | undefined }> {
  if (typeof window === "undefined" || typeof window.Image !== "function") {
    return Promise.resolve({ width: undefined, height: undefined });
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = (width?: number, height?: number) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ width, height });
    };
    const timer = setTimeout(() => finish(undefined, undefined), 60);
    const img = new window.Image();
    img.onload = () => finish(img.naturalWidth || undefined, img.naturalHeight || undefined);
    img.onerror = () => finish(undefined, undefined);
    img.src = dataUrl;
  });
}

function attachmentIcon(attachment: HarnessAttachment) {
  const kind = classifyFile(attachment.name, attachment.mime_type ?? "");
  if (kind === "image") {
    return <ImageIcon className="h-3 w-3 shrink-0 text-[var(--text-muted)]" aria-hidden="true" />;
  }
  if (kind === "code") {
    return <FileCode className="h-3 w-3 shrink-0 text-[var(--text-muted)]" aria-hidden="true" />;
  }
  return <FileText className="h-3 w-3 shrink-0 text-[var(--text-muted)]" aria-hidden="true" />;
}

export const AttachmentDropzone = memo(function AttachmentDropzone({
  ref,
  attachments,
  onAddAttachments,
  onRemoveAttachment,
  compact,
  panelDragActive = false,
  onSpawnWithAttachments,
}: AttachmentDropzoneProps) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [localDragActive, setLocalDragActive] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const isDragging = panelDragActive || localDragActive;

  const ingestFiles = useCallback(
    async (incoming: FileList | File[]) => {
      const files = Array.from(incoming);
      if (files.length === 0) return;

      setErrorMessage(null);
      const remainingSlots = Math.max(0, MAX_ATTACHMENTS - attachments.length);
      if (remainingSlots === 0) {
        setErrorMessage(`Maximum ${MAX_ATTACHMENTS} attachments per command.`);
        return;
      }

      const existingKeys = new Set(
        attachments.map(
          (item) =>
            `${item.attachment.name}:${item.attachment.size_bytes ?? 0}:${item.attachment.path ?? ""}`,
        ),
      );

      const added: CommanderAttachment[] = [];
      const errors: string[] = [];

      for (const file of files.slice(0, remainingSlots)) {
        const electronPath =
          typeof (file as File & { path?: unknown }).path === "string"
            ? ((file as File & { path?: string }).path ?? "").trim() || null
            : null;

        if (isSensitiveFilename(file.name, electronPath)) {
          errors.push(`Skipped sensitive file: ${file.name}`);
          continue;
        }

        const mimeType = inferMimeType(file.name, file.type);
        const kind = classifyFile(file.name, mimeType);
        if (kind === "unsupported") {
          errors.push(`Unsupported file type: ${file.name}`);
          continue;
        }

        const dedupKey = `${file.name}:${file.size}:${electronPath ?? ""}`;
        if (existingKeys.has(dedupKey)) {
          continue;
        }
        existingKeys.add(dedupKey);

        if (kind === "image") {
          if (file.size > MAX_IMAGE_BYTES) {
            errors.push(`${file.name} exceeds the 12 MiB image limit.`);
            continue;
          }
          try {
            const dataUrl = await readBlobAsDataUrl(file);
            const commaIdx = dataUrl.indexOf(",");
            const dataBase64 = commaIdx !== -1 ? dataUrl.slice(commaIdx + 1) : dataUrl;
            if (!dataBase64) {
              errors.push(`Could not read image: ${file.name}`);
              continue;
            }
            const dims = await probeImageDimensions(dataUrl);
            added.push({
              id: nextAttachmentId(),
              attachment: {
                name: file.name,
                path: electronPath,
                mime_type: mimeType,
                size_bytes: file.size,
                content_preview: null,
              },
              imageData: {
                data_base64: dataBase64,
                mime_type: mimeType,
                name: file.name,
                width: dims.width ?? null,
                height: dims.height ?? null,
              },
            });
          } catch {
            errors.push(`Could not read image: ${file.name}`);
          }
          continue;
        }

        if (kind === "pdf") {
          added.push({
            id: nextAttachmentId(),
            attachment: {
              name: file.name,
              path: electronPath,
              mime_type: "application/pdf",
              size_bytes: file.size,
              content_preview: null,
            },
          });
          continue;
        }

        // Text or code file: read bounded UTF-8 preview up to 12 KiB
        try {
          const slice =
            file.size > MAX_TEXT_PREVIEW_BYTES ? file.slice(0, MAX_TEXT_PREVIEW_BYTES) : file;
          const rawText = await readBlobAsText(slice);
          const preview =
            file.size > MAX_TEXT_PREVIEW_BYTES ? `${rawText}\n... (truncated)` : rawText;
          added.push({
            id: nextAttachmentId(),
            attachment: {
              name: file.name,
              path: electronPath,
              mime_type: mimeType,
              size_bytes: file.size,
              content_preview: preview,
            },
          });
        } catch {
          errors.push(`Could not read file: ${file.name}`);
        }
      }

      if (files.length > remainingSlots) {
        errors.push(`Only ${MAX_ATTACHMENTS} attachments allowed at once.`);
      }
      if (errors.length > 0) {
        setErrorMessage(errors[0]);
      }
      if (added.length > 0) {
        onAddAttachments(added);
      }
    },
    [attachments, onAddAttachments],
  );

  const openFilePicker = useCallback(() => {
    setErrorMessage(null);
    const pickFiles = window.cleaDesktop?.pickFiles;
    if (typeof pickFiles === "function") {
      void pickFiles()
        .then((picked) => {
          if (!Array.isArray(picked) || picked.length === 0) return;
          const remainingSlots = Math.max(0, MAX_ATTACHMENTS - attachments.length);
          if (remainingSlots === 0) {
            setErrorMessage(`Maximum ${MAX_ATTACHMENTS} attachments per command.`);
            return;
          }
          const existingKeys = new Set(
            attachments.map(
              (item) =>
                `${item.attachment.name}:${item.attachment.size_bytes ?? 0}:${item.attachment.path ?? ""}`,
            ),
          );
          const added: CommanderAttachment[] = [];
          const errors: string[] = [];

          for (const file of picked.slice(0, remainingSlots)) {
            if (isSensitiveFilename(file.name, file.path)) {
              errors.push(`Skipped sensitive file: ${file.name}`);
              continue;
            }
            const mimeType = inferMimeType(file.name, file.mimeType);
            const kind = classifyFile(file.name, mimeType);
            if (kind === "unsupported") {
              errors.push(`Unsupported file type: ${file.name}`);
              continue;
            }
            const dedupKey = `${file.name}:${file.sizeBytes}:${file.path}`;
            if (existingKeys.has(dedupKey)) continue;
            existingKeys.add(dedupKey);

            added.push({
              id: nextAttachmentId(),
              attachment: {
                name: file.name,
                path: file.path || null,
                mime_type: mimeType,
                size_bytes: file.sizeBytes,
                content_preview:
                  typeof file.contentPreview === "string"
                    ? file.contentPreview.slice(0, 16000)
                    : null,
              },
            });
          }

          if (errors.length > 0) {
            setErrorMessage(errors[0]);
          }
          if (added.length > 0) {
            onAddAttachments(added);
          }
        })
        .catch(() => {
          setErrorMessage("Could not open file picker.");
        });
      return;
    }

    fileInputRef.current?.click();
  }, [attachments, onAddAttachments]);

  useImperativeHandle(
    ref,
    () => ({
      openFilePicker,
      ingestFiles,
    }),
    [openFilePicker, ingestFiles],
  );

  const handleInputChange = (e: ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) {
      void ingestFiles(files);
    }
    e.target.value = "";
  };

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (!localDragActive) {
      setLocalDragActive(true);
    }
  };

  const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
      setLocalDragActive(false);
    }
  };

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    setLocalDragActive(false);
    const files = e.dataTransfer?.files;
    if (files && files.length > 0) {
      void ingestFiles(files);
    }
  };

  const showExpandedZone = isDragging || !compact;

  return (
    <div
      data-testid="commander-attachment-dropzone"
      data-dragging={isDragging ? "true" : "false"}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      className="shrink-0 border-t border-[var(--border)] bg-[var(--bg)] px-3 py-2"
    >
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={ACCEPTED_INPUT_EXTENSIONS}
        onChange={handleInputChange}
        data-testid="commander-file-input"
        aria-label="Choose files to attach"
        className="hidden"
      />

      {errorMessage && (
        <div
          role="alert"
          className="mb-1.5 flex items-center justify-between gap-2 rounded-md border border-red-500/35 bg-red-500/10 px-2 py-1 text-[11px] text-[var(--danger)]"
        >
          <span className="truncate">{errorMessage}</span>
          <button
            type="button"
            onClick={() => setErrorMessage(null)}
            aria-label="Dismiss attachment error"
            className="rounded p-0.5 hover:bg-red-500/15 cursor-pointer"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}

      {attachments.length > 0 && (
        <div
          className="mb-1.5 flex flex-wrap items-center gap-1.5"
          data-testid="commander-attachment-list"
        >
          {attachments.map((item) => {
            const sizeText = formatFileSize(item.attachment.size_bytes);
            return (
              <span
                key={item.id}
                data-testid="commander-attachment-chip"
                title={item.attachment.path || item.attachment.name}
                className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 text-[11px] text-[var(--text)]"
              >
                {attachmentIcon(item.attachment)}
                <span className="truncate max-w-[130px] font-medium">{item.attachment.name}</span>
                {sizeText && (
                  <span className="text-[10px] text-[var(--text-subtle)]">{sizeText}</span>
                )}
                <button
                  type="button"
                  onClick={() => onRemoveAttachment(item.id)}
                  aria-label={`Remove ${item.attachment.name}`}
                  className="ml-0.5 rounded p-0.5 text-[var(--text-subtle)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text)] cursor-pointer"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              </span>
            );
          })}

          {onSpawnWithAttachments && (
            <button
              type="button"
              onClick={onSpawnWithAttachments}
              data-testid="commander-spawn-with-attachments"
              title="Spawn agent directly with attached files"
              className="inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[11px] font-medium text-[var(--text)] transition-colors hover:bg-[var(--bg-subtle)] cursor-pointer"
            >
              <Terminal className="h-3 w-3 text-[var(--text-muted)]" aria-hidden="true" />
              <span>Spawn with files</span>
            </button>
          )}
        </div>
      )}

      {showExpandedZone ? (
        <button
          type="button"
          onClick={openFilePicker}
          data-testid="commander-dropzone-trigger"
          className={cn(
            "flex w-full items-center justify-center gap-2 rounded-lg border border-dashed px-3 py-2 text-[11px] transition-colors cursor-pointer",
            isDragging
              ? "border-[var(--ring)] bg-[var(--surface-elevated)] text-[var(--text)]"
              : "border-[var(--border-strong)] bg-[var(--surface)]/50 text-[var(--text-muted)] hover:border-[var(--text-subtle)] hover:text-[var(--text)]",
          )}
        >
          <Upload className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>
            {isDragging
              ? "Drop PDF, text, code, or image files here"
              : "Drop files or click to attach (PDF, code, TXT, images)"}
          </span>
        </button>
      ) : (
        <div className="flex items-center justify-between gap-2 text-[11px] text-[var(--text-subtle)]">
          <button
            type="button"
            onClick={openFilePicker}
            data-testid="commander-dropzone-trigger"
            className="inline-flex items-center gap-1.5 rounded px-1 py-0.5 text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text)] cursor-pointer"
          >
            <Paperclip className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>Drop or attach files</span>
          </button>
          <span className="font-mono text-[10px] text-[var(--text-subtle)]">PDF · Code · Img</span>
        </div>
      )}
    </div>
  );
});
