# WIP Branch Triage Report: `wip/master-hardening-2026-12-18`

- **Branch triaged:** `wip/master-hardening-2026-12-18` (`1abf851eb1195db69486843d09b642309185be06`)
- **Merge-base with `master`:** `f9a61342fc97ccd344c7e06cf34945646e8e974d`
- **Target `master` HEAD:** `22f6995fdd6b21b7f1edc8d1530d7efc5623d8ed`
- **Integration branch:** `feat/antigravity-harness-and-hardening`
- **Branch deletion verdict:** **SAFE TO DELETE** `wip/master-hardening-2026-12-18` **after** the kept hardening commits from this triage land (branch was **not** deleted during triage).

---

## Executive Summary

`wip/master-hardening-2026-12-18` is a single commit (`1abf851`) branched off `f9a6134` on 2026-12-18 before 19 commits landed on `master` (`735aaaf`..`22f6995`, including `feat/openai-compat-planner-ollama`, `t3/eadbc6ed`, `5ef3496`, `08603b8`, `80dddc5`, `7bd971d`, `22f6995`).

A naive `git diff master..wip/master-hardening-2026-12-18` spans **104 files (+5,836 / -16,756)**, but the vast majority of that diff is **stale snapshot noise** (reverts of files added or evolved on `master` after `f9a6134`). Inspecting the actual WIP delta (`git show f9a6134..1abf851`, **80 files**) reveals:

1. **Partially landed / superseded on `master`:** A small subset of startup-lock and SQLite close hardening landed on `master` in `08603b8`, `142a266`, `aa0dde7`, `5ef3496`, `80dddc5`, and `7bd971d`.
2. **Genuinely valuable, still-missing hardening (KEPT & APPLIED):** Audit log secret/input redaction & per-daemon isolation, MCP secret regex hardening, managed `MemoryStore.run_io` thread pool + graceful daemon shutdown draining, serialized `background_tasks.json` persistence, re-entrant `_prune_lock` & `_bg_tasks_lock` thread safety, consolidation post-completion cancellation guard, stale voice socket disconnect guard, CLI broadcast-event skipping + `CLEA_HOST`/`CLEA_PORT` validation + argparse `%LOCALAPPDATA%` escaping, Electron `dialog.showSaveDialog` undefined-window crash fix, and test env sandbox cleanup.
3. **Dropped / deferred:** Stale reverts of post-`f9a6134` `master` features, formatting-only churn (~50 files), and the 2,000-line structural file relocation (`src/clea/tools/guards.py` → `src/clea/desktop_guards.py` and `src/clea/tools/subprocess_utils.py` → `src/clea/subprocess_utils.py`).
4. **Overlap with Track 3 (`@qwen-auditor`):** **None.** `src/clea/core/task_planner.py` had only 6 formatting-only hunks on `1abf851`, and `src/clea/providers/openai_compat.py` did not exist at `f9a6134`/`1abf851`.

---

## 1. Already Landed or Superseded on `master`

| Area | Files on `wip` (`1abf851`) | Status on `master` (`f9a6134..22f6995`) | Exact `master` Commits |
| :--- | :--- | :--- | :--- |
| **Daemon startup lock ordering & memory close on bind error** | `src/clea/core/daemon.py` (`start()` acquiring `_instance_lock` before `_startup_storage_init`, closing `agent.memory` on rollback) | **Partially landed** — `master` moved `_instance_lock.acquire()` ahead of `_startup_storage_init()` and added `memory.close()` on rollback, while `wip` also rolled back `mcp_host`, `extension_bridge`, `timer_manager`, singletons, `_bg_persist_executor`, and `token_file` (now completed in this pass). | `08603b8` |
| **AuditLogger thread lock & directory ensure** | `src/clea/tools/registry.py` (`self._lock = threading.Lock()` in `AuditLogger`) | **Partially landed** — `master` added `self._lock` and `_dir_ensured` fast-path caching; `wip`'s secret/input redaction, Windows `PermissionError` retry, and `bind_default_audit_log_path()` were still missing and are now applied on top of `master`'s `_dir_ensured` fast-path. | `aa0dde7` |
| **SQLite WAL lifecycle & cache-race guards** | `src/clea/memory/database.py`, `src/clea/memory/consolidation.py` | **Superseded** — `master` landed persistent SQLite WAL connection management, generation-guarded `load_state`/`load_pending` caches, and `ProgrammingError` cleanup. | `142a266`, `5ef3496`, `08603b8` |
| **Daily log mutation locking, undo backup, & orphan trash cleanup** | `src/clea/memory/store.py` | **Superseded** — `master` added `_daily_log_lock`, atomic daily-log pruning with `.daily.json` undo backup, and orphan sidecar cleanup. | `80dddc5`, `7bd971d`, `22f6995` |
| **WinRT media verification & GSMTC caching** | `src/clea/tools/guards.py` (copied into `src/clea/desktop_guards.py` on `wip`) | **Superseded** — `master` modified 159 lines in `src/clea/tools/guards.py` for persistent WinRT loop execution and GSMTC retry caching. | `aa0dde7`, `5ef3496` |
| **Test sandbox planner/provider env scrubbing** | `tests/conftest.py` | **Partially landed** — `master` scrubbed `CLEA_PLANNER_*` and `CLEA_CONSOLIDATION_*` env vars; `wip` additionally scrubbed `CLEA_LIVE_MODEL`, `GEMINI_API_KEY`, `GEMINI_LIVE_API_KEY`, `CLEA_HOST`, `CLEA_PORT`, and removed the host `session_token` copy hack (now merged cleanly). | `81d2d3f`, `42142db` |
| **OpenAI-compatible Ollama planner, performance suite, & extension snapshot optimizations** | Deleted in `master..wip` diff (`.env.example`, `src/clea/config.py`, `src/clea/providers/openai_compat.py`, `src/clea/tools/winrt_loop.py`, `extension/background.js`, `tests/test_openai_compat_planner.py`, `tests/test_performance_optimizations.py`, `ui/src/protocol/store.coalesce.test.ts`, `ui/tests/extension-snapshot.test.ts`, etc.) | **Newer `master` features** — `wip` predates these merges; all `master..wip` removals/reversions are stale snapshot noise and must be ignored. | `735aaaf`..`22f6995` |

---

## 2. Kept & Applied from `wip` (High-Value Remaining Hardening)

Every item below was genuinely missing from `master` (`22f6995`) and has been cleanly ported onto `feat/antigravity-harness-and-hardening`:

### A. Audit Log Secret Redaction & Per-Daemon Isolation
- **`src/clea/tools/registry.py`**:
  - Added `_SENSITIVE_INPUT_TOOLS`, `_SENSITIVE_INPUT_KEYS`, `_SECRET_KEY_EXACT`, `_SECRET_KEY_SUFFIXES`, `_SECRET_VALUE_RE`, and recursive sanitization in `AuditLogger.record()` and `AuditLogger.record_event()`. Typed UI/clipboard arguments (`gui_action`, `ui_act`, `ui_batch`, `execute_ui_plan`, `write_clipboard`, `set_clipboard`, `browser_act`), secret keys (`api_key`, `password`, `*_token`, etc.), and inline credentials (`Authorization: Bearer/Basic/Token ...`, `sk-...`, `AIza...`, PEM private key headers) are redacted to `[REDACTED]` while preserving non-sensitive arguments (e.g. `system_control.value`). Directly enforces `AGENTS.md` ("never logging raw typed or clipboard secrets").
  - Added Windows `PermissionError` exponential-backoff retry in `AuditLogger._append_entry()` while preserving `master`'s `_dir_ensured` optimization.
  - Switched `default_data_dir` import from `clea.memory.store` to `clea.paths`.
  - Added `AuditLogger._explicit_log_path` and `ToolRegistry.bind_default_audit_log_path(log_path)` so default `ToolRegistry()` instances bind cleanly to the daemon's data directory while preserving caller-supplied explicit `AuditLogger(log_path=...)`.
- **`src/clea/mcp/host.py`**:
  - Expanded `_SECRET_VALUE_RE` in `_sanitize_audit_error()` to redact `Authorization: Bearer|Basic|Token <secret>`, `passwd=...`, `sk-...`, and `AIza...` tokens.
- **`src/clea/core/daemon.py` & `src/clea/memory/store.py`**:
  - Added `_resolve_data_base_dir(memory_base_dir)` normalizing legacy `.../memory` layouts.
  - Bound default `ToolRegistry()` audit paths to `<data_base_dir>/logs/audit.jsonl` in `CleaDaemon.__init__` and `build_daemon()`, preventing tests or isolated daemons from leaking audit records into a different `CLEA_DATA_DIR`.
  - Added `logs_dir: Path | None = None` parameter to `MemoryStore.prune_diagnostic_logs()` and wired `CleaDaemon._prune_diagnostic_logs()` so legacy `.../memory` layouts prune `<root>/logs/` cleanly.
  - Updated `daemon_log_path()` to compute the path directly via `default_data_dir()` + `_resolve_data_base_dir()` without instantiating `MemoryStore` (avoiding side-effect SQLite initialization).

### B. Managed Storage I/O Lifecycle, Thread-Safety, & Clean Windows Shutdown
- **`src/clea/memory/store.py`**:
  - Added `MemoryStore.run_io()` backed by a bounded `ThreadPoolExecutor(max_workers=4, thread_name_prefix="clea-mem-io")` with `contextvars.copy_context()`, drained via `executor.shutdown(wait=True, cancel_futures=True)` in `MemoryStore.close()` before closing SQLite — eliminating Windows `WinError 32` file-handle races on daemon stop / tempdir teardown.
  - Upgraded `_DIR_PRUNE_LOCKS` / `_prune_lock` to `threading.RLock` and guarded `append_voice_companion_call()` and `update_transcript_header()` to prevent concurrent prune/append/header corruption.
  - Added `self._bg_tasks_lock = threading.RLock()` around `load_background_tasks()`, `save_background_tasks()`, `record_background_task()`, and `reconcile_orphaned_background_tasks()`.
- **`src/clea/memory/consolidation.py`**:
  - Routed blocking memory/state calls through `self._run_io()` (`memory.run_io` with `asyncio.to_thread` fallback).
  - Set `terminal_emitted = True` **before** `await effective_status_cb(...)` and guarded `except asyncio.CancelledError:` with `if not terminal_emitted:` so cancellation during a terminal status callback cannot overwrite a completed consolidation with `"failed"/"Cancelled"`.
- **`src/clea/memory/facts.py`**, **`src/clea/core/agent.py`**, **`src/clea/tools/memory_tools.py`**:
  - Added optional `io_runner` to `FactBankReconciler` (wired by `AgentLoop` and `build_daemon()`), and routed memory/fact thread offloads in `AgentLoop`, `FactBankReconciler`, and `register_memory_tools()` through `MemoryStore.run_io`.
- **`src/clea/core/daemon.py`**:
  - Added `self._stopping`, `self._persist_tasks`, and serialized single-worker `_bg_persist_executor` (`_submit_bg_persist` / `_shutdown_bg_persist_executor`).
  - Completed `start()` startup ordering (spawning startup tasks after `timer_manager`/`extension_bridge`/`mcp_host` initialize) and full exception rollback (`mcp_host`, `extension_bridge`, `timer_manager`, default singletons, `_bg_persist_executor`, `memory.close()`, `auth.remove_token`).
  - Hardened `stop()` to set `_stopping = True`, close the WebSocket server **before** draining background tasks (preventing disconnecting clients from spawning new background work), drain non-persistence tasks in a bounded loop, await `_persist_tasks` without cancelling mid-write, and shut down `_bg_persist_executor` prior to final orphan reconciliation and `memory.close()`.
  - Guarded `_schedule_diagnostic_log_pruning`, `_reset_session_idle_timer`, `_schedule_consolidation_now`, `_schedule_trash_purge`, and connection-close consolidation with `if self._stopping:`.
  - Routed `activity.cancel`, `chat.send`, and `agent.run` task persistence through `_schedule_record_background_task` so `_recent_task_records` and `background_tasks.json` stay serialized and consistent.
  - Routed blocking memory/storage RPC calls (including post-`f9a6134` read endpoints from `cafa5e4`) through `self._run_memory_io()`.
  - Fixed stale voice socket disconnect race: only tear down an active call when `conn.is_voice and self._call_state != "idle" and not any(c.is_voice for c in self._connections)`.

### C. CLI & Voice Doctor Protocol / Environment Hardening
- **`src/clea/surfaces/cli/main.py`**:
  - Added `_env_host()` and `_env_port()` (validating `1 <= port <= 65535`, falling back cleanly on empty/invalid values).
  - Added `_recv_matching_response(ws, request_id)` to ignore unsolicited broadcast `BaseEvent` frames on `session.new`, `memory.status`, and `memory.reconsolidate`.
  - Escaped `%%LOCALAPPDATA%%\clea` in `voice --diagnose-mic` help text so `clea voice --help` does not crash in `argparse`'s `%`-formatter.
- **`src/clea/surfaces/cli/voice.py`**:
  - Updated `_check_daemon_ping()` to skip unsolicited `BaseEvent` frames until the matching `ResponseFrame` arrives within a 2.0s deadline.
  - Updated `run_voice_doctor()` to honor validated `CLEA_HOST` / `CLEA_PORT` environment variables instead of hardcoding `127.0.0.1:8765`.

### D. Electron Save Dialog Safety & Test Sandbox Determinism
- **`ui/electron/main.ts`**:
  - Fixed `clea:save-file` IPC handler to call `dialog.showSaveDialog(win, saveOptions)` when `win` exists and `dialog.showSaveDialog(saveOptions)` otherwise, preventing an Electron runtime `TypeError` from passing `undefined as BrowserWindow`.
- **`tests/conftest.py` & `tests/test_voice_cli.py`**:
  - Added `CLEA_LIVE_MODEL`, `GEMINI_API_KEY`, `GEMINI_LIVE_API_KEY`, `CLEA_HOST`, and `CLEA_PORT` cleanup in `_sandbox_clea_environment` and removed the host `session_token` copy hack by making `test_voice_doctor_diagnostics_output` self-contained and offline-mocked.

---

## 3. Dropped / Deferred from `wip` (and Why)

1. **All stale reverts in `master..wip` (`~24` files added/evolved after `f9a6134`)**
   - *Reason:* `1abf851` predates `feat/openai-compat-planner-ollama`, `t3/eadbc6ed`, `5ef3496`, `08603b8`, `80dddc5`, and `7bd971d`. Applying them would delete Ollama/OpenAI-compat support, WinRT loop/caching optimizations, UI store coalescing, and daily-log pruning/undo.
2. **Formatting-only churn across ~50 Python and TypeScript files** (`src/clea/core/circuit_breaker.py`, `src/clea/core/protocol.py`, `src/clea/core/task_planner.py`, `src/clea/mcp/config.py`, `src/clea/providers/gemini.py`, `src/clea/surfaces/voice/{config,memory_hooks,runner,win32}.py`, `src/clea/tools/{action_harness,cdp_bridge,clipboard,file_intel,ocr_winrt,system_controls,timers,uia_com,vision,visual_grounding,windows_os}.py`, `ui/src/*`, and ~20 test files)
   - *Reason:* Pure `ruff format` / Prettier line-wrap churn with zero behavioral effect; dropping keeps diffs reviewable and avoids unnecessary merge conflicts.
3. **Structural module relocation: `src/clea/tools/guards.py` → `src/clea/desktop_guards.py` and `src/clea/tools/subprocess_utils.py` → `src/clea/subprocess_utils.py` (+ re-export shims)**
   - *Reason:* Moving the ~2,000-line `guards.py` (which evolved significantly on `master` in `aa0dde7` and `5ef3496`) introduces massive diff churn and does not eliminate the remaining dynamic `importlib.import_module` calls in `src/clea/surfaces/voice/runner.py:2954` and `src/clea/surfaces/voice/memory_hooks.py:949`. Better tackled as a dedicated, cleanly scoped architecture cleanup PR rather than bundled with security/lifecycle hardening.
4. **Minor UI re-export / test act-wrapping tweaks (`ui/src/components/{layout/Sidebar,voice/CallOverlay}.tsx`, `ui/src/features/voice/CallOverlay.test.tsx`)**
   - *Reason:* Non-functional re-export style change and test-only act-wrapping; skipped to keep UI changes minimal (`ui/electron/main.ts` only).

---

## 4. Findings for Track 3 (`@qwen-auditor`)

- `src/clea/core/task_planner.py`: **Zero semantic changes** on `1abf851` (only 6 formatting-only line-wrap hunks).
- `src/clea/providers/openai_compat.py`: **Did not exist** at `f9a6134`/`1abf851` (introduced later on `master` in `735aaaf`).
- **Action needed by `@qwen-auditor`:** None from `wip/master-hardening-2026-12-18`.

---

## 5. Branch Deletion Recommendation

Once the hardening commits from this triage are merged into `master`, **`wip/master-hardening-2026-12-18` (`1abf851`) is safe to delete**. Every unique security, lifecycle, CLI, and Electron fix from `1abf851` has been audited and ported cleanly onto current `master` with deterministic regression tests in `tests/test_wip_hardening_regressions.py`; everything left on `1abf851` is either already on `master`, cosmetic formatting noise, stale history predating `735aaaf`..`22f6995`, or the intentionally deferred `desktop_guards.py`/`subprocess_utils.py` relocation.
