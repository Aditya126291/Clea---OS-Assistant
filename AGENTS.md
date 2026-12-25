# Clea Repository Agent Rules

Read [CLAUDE.md](./CLAUDE.md) for deep protocol, security, and voice pipeline background. This file is the authoritative operational contract for agents working in the Clea repository (and modular domain rules live in `.agent/rules/`, workflows in `.agent/workflows/`, and playbooks in `.agent/skills/`).

## Real Architecture Summary

- **Hub-and-Spoke Localhost Daemon (`src/clea/core/daemon.py`)**: `CleaDaemon` binds strictly to `127.0.0.1` (`localhost` / `::1`) on port `8765` (`CLEA_PORT`). It owns `AgentLoop` (`src/clea/core/agent.py`), `SessionManager` (`src/clea/core/sessions.py`), `TaskPlanner` (`src/clea/core/task_planner.py`), `ToolRegistry` + `AuditLogger` (`src/clea/tools/registry.py`), `MemoryStore` (`src/clea/memory/store.py`), `ConsolidationManager` (`src/clea/memory/consolidation.py`), `McpClientHost` (`src/clea/mcp/host.py`), `TimerManager`, `ClipboardService`, `ScreenVisionService`, and `ExtensionBridge`.
- **Surfaces (Protocol-Only Clients)**:
  - **CLI**: `src/clea/surfaces/cli/main.py` (`clea daemon [--background]`, `clea chat`, `clea voice`, `clea memory status|reconsolidate`, `clea autostart`).
  - **Live Voice**: `src/clea/surfaces/voice/runner.py` (`VoiceRunner`), WASAPI native-rate negotiation + 1280-sample FIFO chunking (`src/clea/surfaces/voice/audio.py`), `openWakeWord` (`src/clea/surfaces/voice/wake_word.py`), Gemini Live backend (`src/clea/surfaces/voice/backends/`).
  - **Web + Electron Desktop UI (`ui/`)**: React 19 + TypeScript + Vite 8 + Tailwind CSS v4 + Zustand (`ui/src/protocol/store.ts`) + Electron shell (`ui/electron/main.ts`, `ui/electron/preload.ts`, `ui/electron/paths.ts`) serving `clea-app://app` from `ui/out/renderer/` (or `ui/dist/`).
  - Surfaces MUST communicate with `CleaDaemon` exclusively over the typed WebSocket protocol (`src/clea/core/protocol.py`, compiled to `ui/src/protocol/generated.ts`). Surfaces MUST NOT import core/memory/tool/provider internals or read user secrets/memory directly.
- **MV3 Browser Extension Bridge (`extension/` + `src/clea/tools/extension_bridge.py`)**: Localhost authenticated WebSocket on `ws://127.0.0.1:8766` (`CLEA_EXT_BRIDGE_PORT`, disable with `off`) using per-install token `%LOCALAPPDATA%\clea\extension_bridge.token`, subprotocol `clea-ext.v1` / `clea-ext.token.<token>`, and `b1..bN` DOM snapshot/act/tab primitives. Falls back to `CDPBridge` (`src/clea/tools/cdp_bridge.py`) when disconnected or on restricted pages (`chrome://`, `edge://`, Web Store).
- **Hybrid Cloud Gemini + Local Ollama `qwen3.5:4b`**:
  - Cloud Gemini (`src/clea/providers/gemini.py`, `DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"`, `GEMINI_API_KEY`, `GEMINI_LIVE_API_KEY`) powers primary chat, Gemini Live voice, and cloud visual grounding.
  - Local Ollama (`src/clea/providers/openai_compat.py`, `OpenAICompatProvider`, `http://127.0.0.1:11434/v1`, `DEFAULT_OPENAI_COMPAT_MODEL = "qwen3.5:4b"`) powers `TaskPlanner` and optional background memory consolidation via `CLEA_PLANNER_*` / `CLEA_CONSOLIDATION_*` (`src/clea/config.py`). Built-in Windows OS APIs (Win32 COM UIA, GDI/DWM, WinRT GSMTC/OCR) and `openWakeWord` ONNX are also used.
- **3-Tier + SQLite WAL/FTS5 Memory (`src/clea/memory/`)**: Stored exclusively outside the repo in `%LOCALAPPDATA%\clea\` (via `src/clea/paths.py`, overridable with `CLEA_DATA_DIR` in tests/dev):
  - Tier 1 Working memory (`src/clea/memory/working.py`)
  - Tier 2 Episodic memory (`memory/episodes/YYYY-MM-DD.md` + `episodic_sessions` / `episodic_sessions_fts` FTS5 BM25 in `memory.db`)
  - Tier 3 Durable facts (`memory/MEMORY.md` + `memory/MEMORY_ARCHIVE.md` + `memory_facts` in `memory.db`)
  - Raw transcripts & soft-delete trash (`logs/transcripts/<session_id>.jsonl`, `logs/transcripts_trash/`).

## Verified Development & Verification Commands (Windows PowerShell)

```powershell
# Python (uv, Python 3.12 — run from repo root)
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync python scripts/gen_ts_types.py --check
uv run --no-sync pytest -q

# Protocol regeneration (required after any edit to src/clea/core/protocol.py)
uv run --no-sync python scripts/gen_ts_types.py
# Inside a junctioned git worktree, set $env:PYTHONPATH = "src" before running direct Python scripts.

# UI & Electron (pnpm.cmd in PowerShell)
pnpm.cmd --dir ui typecheck
pnpm.cmd --dir ui lint
pnpm.cmd --dir ui format:check
pnpm.cmd --dir ui test
pnpm.cmd --dir ui build          # Rebuilds ui/dist/ and ui/out/ (main, preload, renderer)
pnpm.cmd --dir ui desktop:build  # Rebuilds Electron main/preload/renderer into ui/out/
```

## Non-Negotiable Invariants

1. **Strictly Generalized Desktop Automation & Verification-First Honesty**:
   - Never add app-specific hacks or rules tailored to individual apps (e.g., Spotify, Settings, Calculator). Every perception, input, and verification mechanism must generalize across Win32, UWP/WinUI3, Electron/CEF, canvases, and browsers.
   - Never claim a mutating OS goal succeeded when `goal_verified` is `false`. Log sanitized telemetry to `logs/audit.jsonl`; never log raw typed text, clipboard secrets, API keys, or tokens.
2. **Ports & Localhost-Only Binding**:
   - `127.0.0.1:8765`: `CleaDaemon` primary WebSocket (`CLEA_PORT`).
   - `127.0.0.1:8766`: `ExtensionBridge` MV3 browser extension WebSocket (`CLEA_EXT_BRIDGE_PORT`).
   - `127.0.0.1:11434`: Local Ollama OpenAI-compatible API (`CLEA_PLANNER_BASE_URL`).
   - `127.0.0.1:5173`: Vite browser dev server (`CLEA_ALLOWED_ORIGINS`).
   - Never bind any daemon or bridge to `0.0.0.0`. Tests MUST use port `0` or mocks—never bind live `8765`/`8766`.
3. **SQLite WAL Lifecycle & Safe Restart Timing**:
   - `MemoryDatabase` (`src/clea/memory/database.py`) uses a persistent connection under `threading.RLock` with `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, and `PRAGMA wal_checkpoint(TRUNCATE)` on `close()`.
   - `CleaDaemon.start()` acquires `InstanceLock` (`daemon.lock`) before storage init and closes `memory` on startup failure.
   - When restarting `CleaDaemon` (`CleaDaemon` / `CleaVoice` Windows Scheduled Tasks), ALWAYS stop both tasks and **wait at least 2 seconds** before starting `CleaDaemon` so WAL checkpointing and `daemon.lock` release finish cleanly on Windows.
4. **Atomic Daily-Log Pruning, Undo Backup & Legacy Migration Guard**:
   - Daily-log mutations in `MemoryStore` (`src/clea/memory/store.py`) MUST run under `_daily_log_lock` and replace files via `_atomic_replace_file()`.
   - Soft-deleting transcripts prunes matching blocks from `memory/YYYY-MM-DD.md`, writes `<sid>.daily.json` undo backups to `logs/transcripts_trash/`, removes header-only day files, and writes `memory/.legacy_daily_logs_migrated`.
   - Never bypass `_allow_legacy_daily_log_fallback()` or remove `.legacy_daily_logs_migrated`; doing so resurrects deleted conversations on restart.
5. **UI / Electron Build & Launch Rules**:
   - Always run `pnpm.cmd --dir ui build` to rebuild `ui/out/` (and `ui/dist/`) before manual Electron testing (`ui/electron/main.ts` loads `ui/out/main/main.js` and `resolveActiveRendererDir` serves the newest `index.html`).
   - **NEVER launch Electron HUD** (`pnpm desktop:dev`, `electron.exe`, `Clea.exe`) from agent shells.
   - Never hand-edit `ui/src/protocol/generated.ts`; always regenerate from `src/clea/core/protocol.py` and verify `--check`.
6. **6 GB VRAM Budget (RTX 3050 + Ollama `qwen3.5:4b`)**:
   - Target `qwen3.5:4b` at `16384` context (`OLLAMA_CONTEXT_LENGTH=16384`), `reasoning_effort=none`, low temperature (`0.1` auto-default on localhost), and `100% GPU` offload (verify with `ollama ps`). Never introduce larger local models or context sizes that spill onto CPU/RAM.
7. **Protected Live State & Git Safety**:
   - **NEVER** modify, delete, or print secrets from `.env`, `%LOCALAPPDATA%\clea\memory.db`, `%LOCALAPPDATA%\clea\extension_bridge.token`, `%LOCALAPPDATA%\clea\session_token`, or user transcripts/memory files.
   - Use deterministic mocked unit tests with `tmp_path` / `CLEA_DATA_DIR` and zero live desktop hooks.
   - Never push to git remotes without explicit user approval. Do not spawn code-review subagents unless explicitly requested.

## Harness Index

- **Rules**: `.agent/rules/backend-memory-sqlite.md`, `.agent/rules/frontend-electron-protocol.md`, `.agent/rules/windows-runtime-ollama-vram.md`
- **Workflows**: `.agent/workflows/verify-all.md`, `.agent/workflows/safe-daemon-restart.md`, `.agent/workflows/triage-logs.md`
- **Skills**: `.agent/skills/local-qwen-tuning/SKILL.md`, `.agent/skills/mv3-extension-bridge-debug/SKILL.md`, `.agent/skills/memory-store-audit/SKILL.md`
