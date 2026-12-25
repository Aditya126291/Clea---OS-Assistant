---
description: Backend SQLite WAL/FTS5, MemoryStore, daily-log pruning, undo backup, and consolidation safety rules for Clea.
---

# Backend SQLite & Memory Safety Rules

Apply whenever editing `src/clea/memory/`, `src/clea/core/daemon.py` storage lifecycle, or memory-related tests.

## 1. User Data Directory Isolation
- All runtime state MUST stay outside the repo under `default_data_dir()` (`src/clea/paths.py`, resolving `CLEA_DATA_DIR` or `%LOCALAPPDATA%\clea`).
- Tests MUST isolate storage with `tmp_path` / `CLEA_DATA_DIR` and MUST NEVER read or mutate live `%LOCALAPPDATA%\clea\memory.db`, `memory/`, `logs/`, `session_token`, or `extension_bridge.token`.

## 2. SQLite WAL Lifecycle (`src/clea/memory/database.py`)
- `MemoryDatabase` maintains a single persistent `sqlite3.Connection` guarded by `threading.RLock`, configured with `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`, `PRAGMA synchronous=NORMAL`, and `PRAGMA foreign_keys=ON`.
- Always perform reads/writes through `MemoryDatabase._connect()` so transactions commit/rollback cleanly, `_mutation_version` increments on changes, and `sqlite3.ProgrammingError` rolls back and resets `_conn_box[0]` safely.
- `MemoryDatabase.close()` MUST execute `PRAGMA wal_checkpoint(TRUNCATE)`, reset `_schema_ensured = False` and `_wal_configured = False`, and close the connection.
- `CleaDaemon.start()` (`src/clea/core/daemon.py`) MUST acquire `InstanceLock` (`daemon.lock`) BEFORE running `_startup_storage_init`, and MUST call `self.agent.memory.close()` if startup raises before serving.
- Do not index synthetic sessions (`is_synthetic_episodic_session`, e.g. `voice_companion`) into `episodic_sessions` / `episodic_sessions_fts`.
- Sanitize all FTS5 user queries through `sanitize_fts5_query()` and preserve the parameterized `LIKE` fallback on `sqlite3.OperationalError`.

## 3. Atomic Daily-Log Pruning, Undo Backups & Migration Guard (`src/clea/memory/store.py`)
- Every write or prune to `memory/YYYY-MM-DD.md` MUST hold `self._daily_log_lock` (`_DIR_DAILY_LOG_LOCKS`) and write via a unique `.tmp.<uuid>` file followed by `_atomic_replace_file()` (which retries Windows `PermissionError` with backoff and cleans up the temp file on failure).
- Soft-deleting conversations (`delete_transcript`, `delete_all_transcripts`):
  - Must never allow deleting `voice_companion` (`VOICE_COMPANION_SESSION_ID`).
  - Must move `<session_id>.jsonl` to `logs/transcripts_trash/` with `<session_id>.meta.json`.
  - Must prune exact session blocks from `memory/YYYY-MM-DD.md` via `_prune_daily_log_blocks(..., backup_in_trash=True)`, removing day files that become empty or header-only and writing `<session_id>.daily.json` undo backups to `logs/transcripts_trash/`.
  - Must write `memory/.legacy_daily_logs_migrated` atomically via `_mark_legacy_migration_complete()`.
- Restoring conversations (`undo_delete_transcript`) MUST restore `<session_id>.jsonl`, episode backups (`<session_id>.episode.json`), and daily-log backups (`<session_id>.daily.json`) via `_restore_daily_log_from_trash()` without duplicating existing blocks.
- `purge_trash()` MUST clean up both expired `.jsonl` entries and any orphaned `.daily.json`, `.episode.json`, and `.meta.json` sidecar files.
- Never weaken `_allow_legacy_daily_log_fallback()`: once `memory/.legacy_daily_logs_migrated` or `logs/transcripts/` exists, legacy daily logs MUST NOT resurrect deleted conversations.

## 4. Secret Filtering, Path Containment & Consolidation Resilience
- Reject secrets/credentials in both `MemoryStore.add_or_update_entry()` and `MemoryDatabase.add_fact()`/`update_fact()` via `is_secret_or_sensitive()`.
- Enforce strict session ID validation (`^[a-zA-Z0-9_-]{1,64}$`) and path containment before any transcript or trash filesystem operation.
- Never drop `stated` or `confirmed` entries in `MEMORY.md` during cap enforcement; only archive oldest `inferred-low-confidence` entries to `memory/MEMORY_ARCHIVE.md` and preserve `MEMORY.md.bak`.
- `prune_diagnostic_logs()` MUST hold `_prune_lock`, NEVER touch `MEMORY.md`, `episodes/`, or saved history threads (`session_id != voice_companion`), and must adjust `consolidation_state.json` checkpoints when trimming `voice_companion.jsonl`.
