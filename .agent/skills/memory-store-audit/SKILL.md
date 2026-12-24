---
name: memory-store-audit
description: >-
  Audit Clea's 3-tier memory store, SQLite WAL/FTS5 database, daily logs, trash
  sidecars, and consolidation queues strictly read-only. Use when investigating
  missing or resurrected conversations, FTS5 search anomalies, consolidation
  backlogs, or MEMORY.md drift.
---

# Read-Only Memory Store Auditing Playbook

## Hard Safety Rules

- **Strictly read-only:** NEVER edit, delete, vacuum, checkpoint, or mutate live files under `%LOCALAPPDATA%\clea\` (`memory.db`, `memory.db-wal`, `memory.db-shm`, `memory\*`, `logs\transcripts\*`, `logs\transcripts_trash\*`).
- **Privacy & secret hygiene:** Summarize counts, schemas, IDs, statuses, and timestamps. Avoid dumping full private transcripts or personal facts unless the user explicitly asks, and never print secrets/tokens.

## Storage Layout (`%LOCALAPPDATA%\clea\`)

- `memory.db` (`src/clea/memory/database.py`): SQLite WAL database containing:
  - `episodic_sessions` + `episodic_sessions_fts` (FTS5 `porter unicode61` virtual table + insert/update/delete sync triggers)
  - `memory_facts` (Tier 3 structured facts: `preference`, `environment`, `project`, `workflow`, `identity`, `constraint`; statuses `active`, `superseded`, `deleted`)
- `memory/MEMORY.md` (+ `MEMORY.md.bak`, `MEMORY_ARCHIVE.md`): Tier 3 Markdown durable facts with fixed sections (`Profile`, `Preferences`, `Environment`, `Projects`, `Decisions`, `Open Threads`).
- `memory/episodes/YYYY-MM-DD.md`: Tier 2 per-session Markdown episode summaries.
- `memory/YYYY-MM-DD.md`: Legacy/daily Markdown logs pruned atomically on transcript deletion.
- `memory/.legacy_daily_logs_migrated`: One-time marker gating legacy daily-log fallback so deleted conversations are never resurrected.
- `memory/consolidation_state.json` & `memory/pending_sessions.json`: Consolidation checkpoints and exponential-backoff retry queue (`src/clea/memory/consolidation.py`).
- `logs/transcripts/<session_id>.jsonl` & `logs/transcripts_trash/<session_id>.{jsonl,meta.json,episode.json,daily.json}`: Raw session transcripts and 10-second undo trash.

## Step 1: Inventory Live Memory & Trash Files (Read-Only)

```powershell
$base = "$env:LOCALAPPDATA\clea"
@(
  "$base\memory.db",
  "$base\memory.db-wal",
  "$base\memory\MEMORY.md",
  "$base\memory\MEMORY_ARCHIVE.md",
  "$base\memory\.legacy_daily_logs_migrated",
  "$base\memory\consolidation_state.json",
  "$base\memory\pending_sessions.json"
) | ForEach-Object {
  $exists = Test-Path $_
  $size = if ($exists) { (Get-Item $_).Length } else { 0 }
  [PSCustomObject]@{ Path = $_.Replace($base, "%LOCALAPPDATA%\clea"); Exists = $exists; Bytes = $size }
} | Format-Table -AutoSize

Write-Host ("Transcripts (.jsonl): " + (Get-ChildItem "$base\logs\transcripts\*.jsonl" -ErrorAction SilentlyContinue).Count)
Write-Host ("Episode files (.md):  " + (Get-ChildItem "$base\memory\episodes\*.md" -ErrorAction SilentlyContinue).Count)
Write-Host ("Daily log files:      " + (Get-ChildItem "$base\memory\????-??-??.md" -ErrorAction SilentlyContinue).Count)
Write-Host ("Trash files total:    " + (Get-ChildItem "$base\logs\transcripts_trash" -File -ErrorAction SilentlyContinue).Count)
```

Check for orphaned trash sidecars (`.daily.json`, `.episode.json`, `.meta.json` whose `.jsonl` is absent):

```powershell
$trash = "$env:LOCALAPPDATA\clea\logs\transcripts_trash"
if (Test-Path $trash) {
  Get-ChildItem $trash -File | Where-Object { $_.Name -match '\.(daily|episode|meta)\.json$' } | ForEach-Object {
    $sid = $_.Name -replace '\.(daily|episode|meta)\.json$', ''
    if (-not (Test-Path (Join-Path $trash "$sid.jsonl"))) {
      Write-Host "Orphan sidecar: $($_.Name)"
    }
  }
}
```

## Step 2: Audit `memory.db` Strictly Read-Only (`mode=ro` + `PRAGMA query_only=ON`)

Never open the live database read-write and never run `PRAGMA wal_checkpoint` from an audit script:

```powershell
uv run --no-sync python -c @"
import os, pathlib, sqlite3
db = pathlib.Path(os.environ['LOCALAPPDATA']) / 'clea' / 'memory.db'
if not db.exists():
    print('memory.db not found')
    raise SystemExit(0)
uri = db.resolve().as_uri() + '?mode=ro'
conn = sqlite3.connect(uri, uri=True, timeout=5.0)
conn.execute('PRAGMA query_only = ON;')
conn.execute('PRAGMA busy_timeout = 5000;')
print('journal_mode:', conn.execute('PRAGMA journal_mode;').fetchone()[0])
print('episodic_sessions:', conn.execute('SELECT COUNT(*) FROM episodic_sessions').fetchone()[0])
print('episodic_sessions_fts:', conn.execute('SELECT COUNT(*) FROM episodic_sessions_fts').fetchone()[0])
print('synthetic_voice_companion_rows:', conn.execute("SELECT COUNT(*) FROM episodic_sessions WHERE LOWER(session_id) = 'voice_companion'").fetchone()[0])
print('memory_facts_by_status:', conn.execute('SELECT status, COUNT(*) FROM memory_facts GROUP BY status').fetchall())
print('memory_facts_by_category:', conn.execute("SELECT category, COUNT(*) FROM memory_facts WHERE status = 'active' GROUP BY category").fetchall())
conn.close()
"@
```

Expected invariants:
- `journal_mode` is `wal`.
- `episodic_sessions` count matches `episodic_sessions_fts` count (triggers in sync).
- `synthetic_voice_companion_rows` is `0`.

## Step 3: Check Consolidation Status via Daemon CLI (When Daemon Is Running)

```powershell
uv run --no-sync clea memory status
```

To inspect `pending_sessions.json` counts offline (read-only):

```powershell
$pending = "$env:LOCALAPPDATA\clea\memory\pending_sessions.json"
if (Test-Path $pending) {
  $data = Get-Content $pending -Raw | ConvertFrom-Json
  $props = $data.PSObject.Properties
  Write-Host ("Pending/failed entries in pending_sessions.json: " + $props.Count)
}
```

## Step 4: Run Deterministic Mocked Memory Tests

```powershell
uv run --no-sync pytest tests/test_memory.py tests/test_three_tier_memory.py tests/test_memory_redesign.py tests/test_memory_consolidation_ui.py -q
```
