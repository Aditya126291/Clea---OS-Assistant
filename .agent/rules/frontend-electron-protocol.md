---
description: Frontend React, Zustand store, Electron security/build, and protocol codegen rules for Clea UI.
---

# Frontend, Electron & Protocol Rules

Apply whenever editing `src/clea/core/protocol.py`, `scripts/gen_ts_types.py`, `ui/src/`, or `ui/electron/`.

## 1. Protocol Single Source of Truth
- `src/clea/core/protocol.py` is the single source of truth for all WebSocket `RequestFrame`, `ResponseFrame`, `EventFrame`, and `METHOD_RESULTS` schemas.
- **NEVER hand-edit `ui/src/protocol/generated.ts`.**
- After any change to `src/clea/core/protocol.py`, regenerate and verify:
  ```powershell
  uv run --no-sync python scripts/gen_ts_types.py
  uv run --no-sync python scripts/gen_ts_types.py --check
  ```
  (Inside a junctioned git worktree, set `$env:PYTHONPATH = "src"` first.)

## 2. Hub-and-Spoke UI Boundaries & Dev Mocks
- `ui/` is a pure WebSocket client (`ui/src/protocol/client.ts` + `ui/src/protocol/store.ts`). It MUST NOT read memory/transcript/config files directly or store API keys/secrets.
- Gate all dev-only panels and helpers behind `import.meta.env.DEV` (and `VITE_CLEA_MOCKS === "true"` where applicable) so production bundles dead-code-eliminate them. `ui/dev-token-plugin.ts` is dev-server only.

## 3. Zustand Store Concurrency & Deletion Sync (`ui/src/protocol/store.ts`)
- Coalesce bursty list/memory reloads through `coalesceLoad(..., { trailing: true })` so rapid events do not stampede the daemon.
- Guard async conversation resume/open flows (`openConversation`, `retryResume`, `newSession`) with `sessionEpoch` so stale responses cannot overwrite a newer active session or clobber the user's current view (`newSession({ preserveView: true })`).
- Keep `conversations`, `transcripts`, `selectedTranscript`, `selectedConversation`, and `memory` synchronized across `deleteConversation`, `deleteAllConversations`, `undoDelete`, `conversation_deleted` broadcast events, and `"not found"` resume errors.
- Preserve `selectedMemoryDay` across `loadMemory()` refreshes when the selected day still exists; fall back to `days[0] ?? null` only when it was removed.
- Exclude `chat_turn` tasks from the Activity view (only show `background_task`, `scheduled`, and `agent_run`).

## 4. Electron Shell Security & Mandatory `ui/out/` Rebuilds (`ui/electron/`)
- Maintain strict BrowserWindow hardening in `ui/electron/main.ts`: `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`, `webSecurity: true`, strict `PROD_CSP`, `setWindowOpenHandler(() => ({ action: "deny" }))`, and `will-navigate` origin checks.
- `clea-app://app` must stay scoped strictly inside the resolved renderer directory via `resolveRendererAssetPath()` (rejecting `..`, `%2e%2e`, and backslashes).
- `clea:get-connection` (`readDaemonConnection()` in `ui/electron/paths.ts`) MUST re-read `session_token` fresh from disk on every connect/reconnect—never cache the token across reconnects.
- **Rebuild before Electron testing**: `ui/package.json` entry is `./out/main/main.js`, and `resolveActiveRendererDir()` picks the newest `index.html` between `ui/out/renderer/` and `ui/dist/`. After any `ui/` edit, run:
  ```powershell
  pnpm.cmd --dir ui typecheck
  pnpm.cmd --dir ui lint
  pnpm.cmd --dir ui test
  pnpm.cmd --dir ui build
  ```
- **NEVER launch Electron HUD** (`pnpm.cmd --dir ui desktop:dev`, `electron.exe`, `Clea.exe`) from agent shells. Report build/test results and let the user launch Electron manually.
