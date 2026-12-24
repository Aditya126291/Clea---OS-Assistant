---
description: Windows runtime safety, daemon/voice ports, Task Scheduler restarts, Ollama qwen3.5:4b 6 GB VRAM limits, and shell hygiene.
---

# Windows Runtime, Ollama & VRAM Safety Rules

Apply to all runtime diagnostics, provider/planner changes, daemon lifecycle operations, and shell commands on Windows.

## 1. Localhost Port Allocation (Verified in Code)
- `127.0.0.1:8765` — `CleaDaemon` primary WebSocket (`DEFAULT_PORT = 8765`, env `CLEA_PORT`).
- `127.0.0.1:8766` — `ExtensionBridge` MV3 browser extension WebSocket (`DEFAULT_EXT_BRIDGE_PORT = 8766`, env `CLEA_EXT_BRIDGE_PORT`, disable with `off`).
- `127.0.0.1:11434` — Local Ollama OpenAI-compatible API (`DEFAULT_OPENAI_COMPAT_BASE_URL = "http://127.0.0.1:11434/v1"`).
- `127.0.0.1:5173` — Vite browser dev server (`ui/electron.vite.config.ts`).
- `127.0.0.1:9222` — Legacy Chromium CDP HTTP probe fallback (`src/clea/tools/cdp_bridge.py`).
- Never bind Clea services to `0.0.0.0`. Unit/integration tests MUST bind port `0` or use mocked transports—never start live daemon/voice processes on `8765`/`8766` in tests.

## 2. Windows Task Scheduler & Mandatory 2-Second Restart Wait
- Background services are managed as interactive current-user Task Scheduler logon tasks (`src/clea/surfaces/cli/autostart.py`):
  - `CleaDaemon`: `pythonw.exe -m clea daemon --background` (logs to `%LOCALAPPDATA%\clea\logs\daemon.log`, lock at `daemon.lock`).
  - `CleaVoice`: `pythonw.exe -m clea.surfaces.cli.main voice` (logs to `%LOCALAPPDATA%\clea\logs\voice.log`, lock at `voice.lock`, `PT5S` logon delay).
- When restarting `CleaDaemon`, ALWAYS stop `CleaVoice` and `CleaDaemon`, wait **at least 2 seconds** (`Start-Sleep -Seconds 2`) so SQLite WAL checkpointing (`PRAGMA wal_checkpoint(TRUNCATE)`), `daemon.lock`, and sockets release cleanly, and only then start `CleaDaemon` followed by `CleaVoice`.
- Never launch Electron HUD from agent shells.

## 3. RTX 3050 (6 GB VRAM) & Local Ollama `qwen3.5:4b` Constraints
- Target local model: `qwen3.5:4b` on `http://127.0.0.1:11434/v1` with `OLLAMA_CONTEXT_LENGTH=16384` and **100% GPU** offload (verify with `ollama ps`).
- Do not load larger models (e.g. 7B/8B/14B) or oversized contexts that exceed 6 GB VRAM and spill layers onto CPU/system RAM.
- Keep `CLEA_PLANNER_REASONING_EFFORT=none` for fast non-thinking local tool calls; `OpenAICompatProvider` (`src/clea/providers/openai_compat.py`) sends top-level `reasoning_effort` (never Ollama-native `think: false` which `/v1/chat/completions` ignores), enables `compact_tool_schemas=True` on localhost, and auto-defaults `temperature=0.1` (`src/clea/config.py`).
- Keep `TaskPlanner` tool schemas lean (`_PLANNER_OPTIONAL_TOOL_GROUPS` in `src/clea/core/task_planner.py`) so prompt size fits comfortably inside the 16384-token budget.

## 4. Protected Live Files & Secret Hygiene
- NEVER edit, overwrite, delete, or print contents of:
  - `.env`
  - `%LOCALAPPDATA%\clea\memory.db` (and `-wal` / `-shm`)
  - `%LOCALAPPDATA%\clea\extension_bridge.token`
  - `%LOCALAPPDATA%\clea\session_token`
  - `%LOCALAPPDATA%\clea\memory\*` and `%LOCALAPPDATA%\clea\logs\transcripts\*`
- When triaging logs or checking token existence, check `Test-Path` / file length / ACLs only—never echo token strings, `GEMINI_API_KEY`, `GEMINI_LIVE_API_KEY`, `CLEA_PLANNER_API_KEY`, or raw clipboard contents.

## 5. Windows PowerShell 5.1 Hygiene
- Do not chain commands with `&&` or `||` in Windows PowerShell 5.1; use `;` with `$LASTEXITCODE` checks.
- Prefer `pnpm.cmd --dir ui ...` over bare `pnpm` in PowerShell scripts to avoid execution-policy `.ps1` shim issues.
- Use `uv run --no-sync ...` to avoid unintended lockfile/venv mutations during verification.
