"""Isolated SQLite WAL append-only trajectory store backing Clea Harness runs.

Stores high-frequency run projections (``harness_runs``) and append-only replay
events (``harness_events``) in ``%LOCALAPPDATA%\\clea\\harness.db``, keeping
``memory.db`` completely free of Harness write contention.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from clea.harness.cli_runner import (
    format_ssh_workspace_uri,
    is_ssh_workspace_uri,
    parse_ssh_workspace_uri,
)
from clea.paths import default_data_dir
from clea.tools.registry import (
    _sanitize_audit_arguments,
    _sanitize_audit_string,
    _sanitize_audit_value,
)

logger = logging.getLogger(__name__)

_UPDATABLE_RUN_COLUMNS: frozenset[str] = frozenset(
    {
        "title",
        "status",
        "adapter",
        "active_model",
        "effort",
        "goal_mode",
        "cli_session_id",
        "attachments",
        "interaction_mode",
        "permission_mode",
        "model_route",
        "workspace_path",
        "branch_name",
        "provider_route",
        "source_chat_session_id",
        "goal",
        "steps_taken",
        "max_steps",
        "goal_verified",
        "verification_scope",
        "input_tokens",
        "output_tokens",
        "cloud_tokens",
        "last_hop_input_tokens",
        "last_hop_output_tokens",
        "summary",
        "error",
        "finished_at",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _new_id() -> str:
    return uuid4().hex


def _close_sqlite_conn_quietly(conn_box: list[sqlite3.Connection | None]) -> None:
    conn = conn_box[0]
    conn_box[0] = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _sanitize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Redact secrets/credentials and sensitive typed inputs before persisting to harness.db."""
    cleaned = _sanitize_audit_value(payload, redact_input_keys=False)
    if not isinstance(cleaned, dict):
        return {}
    tool_name = cleaned.get("tool")
    arguments = cleaned.get("arguments")
    if isinstance(tool_name, str) and tool_name.strip() and isinstance(arguments, dict):
        cleaned["arguments"] = _sanitize_audit_arguments(tool_name, arguments)
    return cleaned


def _sanitize_attachments(attachments: Any) -> list[dict[str, Any]]:
    """Normalize and redact run attachment metadata/previews before persisting."""
    if not attachments or not isinstance(attachments, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for raw in attachments:
        if hasattr(raw, "model_dump"):
            item = raw.model_dump()
        elif isinstance(raw, dict):
            item = dict(raw)
        else:
            continue
        sanitized = _sanitize_payload(item)
        name = _sanitize_audit_string(str(sanitized.get("name") or "").strip())
        if not name:
            continue
        raw_path = sanitized.get("path")
        path_val = (
            _sanitize_audit_string(str(raw_path).strip())
            if isinstance(raw_path, str) and raw_path.strip()
            else None
        )
        mime_val = str(sanitized.get("mime_type") or "text/plain").strip() or "text/plain"
        try:
            size_val = max(0, int(sanitized.get("size_bytes") or 0))
        except (TypeError, ValueError):
            size_val = 0
        raw_preview = sanitized.get("content_preview")
        preview_val = (
            _sanitize_audit_string(str(raw_preview))[:16000]
            if isinstance(raw_preview, str)
            else None
        )
        out.append(
            {
                "name": name,
                "path": path_val,
                "mime_type": mime_val,
                "size_bytes": size_val,
                "content_preview": preview_val,
            }
        )
    return out


def _normalize_project_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("Project path must not be empty")
    if is_ssh_workspace_uri(cleaned):
        host, remote_path = parse_ssh_workspace_uri(cleaned)
        return format_ssh_workspace_uri(host, remote_path)
    return str(Path(cleaned).expanduser().resolve(strict=False))


def _row_to_project_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "project_id": str(row["project_id"]),
        "name": str(row["name"]),
        "path": str(row["path"]),
        "last_opened_at": str(row["last_opened_at"]),
        "created_at": str(row["created_at"]),
    }


def _row_to_run_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_gv = row["goal_verified"]
    goal_verified: bool | None = None if raw_gv is None else bool(raw_gv)
    keys = set(row.keys())
    raw_adapter = row["adapter"] if "adapter" in keys else "clea_local"
    adapter = str(raw_adapter or "clea_local").strip() or "clea_local"
    active_model = row["active_model"] if "active_model" in keys else None
    effort = row["effort"] if "effort" in keys else None
    raw_goal_mode = row["goal_mode"] if "goal_mode" in keys else "auto"
    goal_mode = str(raw_goal_mode or "auto").strip() or "auto"
    cli_session_id = row["cli_session_id"] if "cli_session_id" in keys else None
    raw_attachments_json = row["attachments_json"] if "attachments_json" in keys else "[]"
    try:
        parsed_attachments = json.loads(raw_attachments_json or "[]")
    except Exception:
        parsed_attachments = []
    attachments = _sanitize_attachments(parsed_attachments)
    last_hop_in = int(row["last_hop_input_tokens"] or 0) if "last_hop_input_tokens" in keys else 0
    last_hop_out = (
        int(row["last_hop_output_tokens"] or 0) if "last_hop_output_tokens" in keys else 0
    )
    return {
        "run_id": str(row["run_id"]),
        "title": str(row["title"]),
        "status": str(row["status"]),
        "adapter": adapter,
        "active_model": str(active_model) if active_model is not None else None,
        "effort": str(effort) if effort is not None else None,
        "goal_mode": goal_mode,
        "cli_session_id": cli_session_id,
        "attachments": attachments,
        "interaction_mode": str(row["interaction_mode"]),
        "permission_mode": str(row["permission_mode"]),
        "model_route": str(row["model_route"]),
        "workspace_path": row["workspace_path"],
        "branch_name": row["branch_name"],
        "provider_route": str(row["provider_route"]),
        "source_chat_session_id": row["source_chat_session_id"],
        "goal": str(row["goal"]),
        "steps_taken": int(row["steps_taken"]),
        "max_steps": int(row["max_steps"]),
        "goal_verified": goal_verified,
        "verification_scope": str(row["verification_scope"]),
        "input_tokens": int(row["input_tokens"]),
        "output_tokens": int(row["output_tokens"]),
        "cloud_tokens": int(row["cloud_tokens"]),
        "last_hop_input_tokens": last_hop_in,
        "last_hop_output_tokens": last_hop_out,
        "latest_seq": int(row["latest_seq"]),
        "summary": str(row["summary"]),
        "error": row["error"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "finished_at": row["finished_at"],
    }


def _row_to_event_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"])
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "run_id": str(row["run_id"]),
        "seq": int(row["seq"]),
        "event_id": str(row["event_id"]),
        "item_id": row["item_id"],
        "event_type": str(row["event_type"]),
        "occurred_at": str(row["occurred_at"]),
        "payload": payload,
    }


class HarnessEventStore:
    """Thread-safe SQLite WAL store for Harness run projections and event replay."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        resolved = (
            Path(db_path).expanduser().resolve()
            if db_path is not None
            else (default_data_dir() / "harness.db").resolve()
        )
        self.db_path = resolved
        self._lock = threading.RLock()
        self._schema_ensured = False
        self._wal_configured = False
        self._conn_box: list[sqlite3.Connection | None] = [None]
        self._mutation_version: int = 0
        self._finalizer = weakref.finalize(self, _close_sqlite_conn_quietly, self._conn_box)

    def _open_persistent_conn_locked(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        need_wal = not self._wal_configured or not self.db_path.exists()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA cache_size=-8000;")
            if need_wal:
                conn.execute("PRAGMA journal_mode=WAL;")
                self._wal_configured = True
        except Exception:
            conn.close()
            raise
        self._conn_box[0] = conn
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._conn_box[0]
            if conn is not None and not self.db_path.exists():
                try:
                    conn.close()
                except Exception:
                    pass
                self._conn_box[0] = None
                conn = None
                self._schema_ensured = False
                self._wal_configured = False
            if conn is None:
                conn = self._open_persistent_conn_locked()
            changes_before = conn.total_changes
            try:
                yield conn
                if conn.in_transaction:
                    conn.commit()
                if conn.total_changes != changes_before:
                    self._mutation_version += 1
            except sqlite3.ProgrammingError:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    pass
                self._conn_box[0] = None
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def ensure_schema(self) -> None:
        """Create ``harness_meta``, ``harness_runs``, and ``harness_events`` tables."""
        with self._lock:
            if self._schema_ensured and self.db_path.exists():
                return
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS harness_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    INSERT OR IGNORE INTO harness_meta (key, value)
                    VALUES ('global_seq', '0');

                    CREATE TABLE IF NOT EXISTS harness_runs (
                        run_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        status TEXT NOT NULL,
                        adapter TEXT NOT NULL DEFAULT 'clea_local',
                        active_model TEXT,
                        effort TEXT,
                        goal_mode TEXT NOT NULL DEFAULT 'auto',
                        cli_session_id TEXT,
                        attachments_json TEXT NOT NULL DEFAULT '[]',
                        interaction_mode TEXT NOT NULL DEFAULT 'execute',
                        permission_mode TEXT NOT NULL DEFAULT 'supervised',
                        model_route TEXT NOT NULL DEFAULT 'auto',
                        workspace_path TEXT,
                        branch_name TEXT,
                        provider_route TEXT NOT NULL DEFAULT 'local',
                        source_chat_session_id TEXT,
                        goal TEXT NOT NULL,
                        steps_taken INTEGER NOT NULL DEFAULT 0,
                        max_steps INTEGER NOT NULL DEFAULT 35,
                        goal_verified INTEGER,
                        verification_scope TEXT NOT NULL DEFAULT 'dispatch_only',
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        cloud_tokens INTEGER NOT NULL DEFAULT 0,
                        last_hop_input_tokens INTEGER NOT NULL DEFAULT 0,
                        last_hop_output_tokens INTEGER NOT NULL DEFAULT 0,
                        latest_seq INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT '',
                        error TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        finished_at TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_harness_runs_updated
                        ON harness_runs(updated_at DESC);

                    CREATE TABLE IF NOT EXISTS harness_projects (
                        project_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        path TEXT NOT NULL UNIQUE,
                        last_opened_at TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_harness_projects_last_opened
                        ON harness_projects(last_opened_at DESC);

                    CREATE TABLE IF NOT EXISTS harness_events (
                        run_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        event_id TEXT NOT NULL,
                        item_id TEXT,
                        event_type TEXT NOT NULL,
                        occurred_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (run_id, seq),
                        FOREIGN KEY (run_id) REFERENCES harness_runs(run_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_harness_events_run_item
                        ON harness_events(run_id, item_id);

                    CREATE INDEX IF NOT EXISTS idx_harness_events_run_type_seq
                        ON harness_events(run_id, event_type, seq);

                    CREATE TABLE IF NOT EXISTS harness_checkpoints (
                        checkpoint_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        turn_index INTEGER NOT NULL,
                        from_ref TEXT NOT NULL,
                        to_ref TEXT NOT NULL,
                        diff_stat TEXT NOT NULL DEFAULT '',
                        changed_files_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (run_id) REFERENCES harness_runs(run_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_harness_checkpoints_run_turn
                        ON harness_checkpoints(run_id, turn_index DESC);
                    """
                )
                existing_cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(harness_runs)").fetchall()
                }
                if "adapter" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE harness_runs "
                        "ADD COLUMN adapter TEXT NOT NULL DEFAULT 'clea_local'"
                    )
                if "cli_session_id" not in existing_cols:
                    conn.execute("ALTER TABLE harness_runs ADD COLUMN cli_session_id TEXT")
                if "attachments_json" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE harness_runs "
                        "ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "active_model" not in existing_cols:
                    conn.execute("ALTER TABLE harness_runs ADD COLUMN active_model TEXT")
                if "effort" not in existing_cols:
                    conn.execute("ALTER TABLE harness_runs ADD COLUMN effort TEXT")
                if "goal_mode" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE harness_runs ADD COLUMN goal_mode TEXT NOT NULL DEFAULT 'auto'"
                    )
                if "last_hop_input_tokens" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE harness_runs "
                        "ADD COLUMN last_hop_input_tokens INTEGER NOT NULL DEFAULT 0"
                    )
                if "last_hop_output_tokens" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE harness_runs "
                        "ADD COLUMN last_hop_output_tokens INTEGER NOT NULL DEFAULT 0"
                    )
            self._schema_ensured = True

    def _bump_global_seq_locked(self, conn: sqlite3.Connection) -> int:
        conn.execute(
            """
            UPDATE harness_meta
            SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
            WHERE key = 'global_seq'
            """
        )
        row = conn.execute("SELECT value FROM harness_meta WHERE key = 'global_seq'").fetchone()
        return int(row["value"]) if row is not None else 0

    def get_global_seq(self) -> int:
        """Return the current monotonically increasing global sequence number."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM harness_meta WHERE key = 'global_seq'").fetchone()
            return int(row["value"]) if row is not None else 0

    def create_run(
        self,
        *,
        goal: str,
        run_id: str | None = None,
        title: str | None = None,
        status: str = "running",
        adapter: str = "clea_local",
        active_model: str | None = None,
        effort: str | None = None,
        goal_mode: str = "auto",
        cli_session_id: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        interaction_mode: str = "execute",
        permission_mode: str = "supervised",
        model_route: str = "auto",
        provider_route: str = "local",
        workspace_path: str | None = None,
        branch_name: str | None = None,
        source_chat_session_id: str | None = None,
        max_steps: int = 35,
    ) -> dict[str, Any]:
        """Insert a new ``harness_runs`` row and return its projection dict."""
        self.ensure_schema()
        rid = (run_id or "").strip() or _new_id()
        safe_goal = _sanitize_audit_string(goal.strip())
        safe_title = _sanitize_audit_string((title or safe_goal[:80] or "Harness Run").strip())
        safe_adapter = str(adapter or "clea_local").strip() or "clea_local"
        safe_active_model = (
            _sanitize_audit_string(active_model.strip())
            if isinstance(active_model, str) and active_model.strip()
            else None
        )
        safe_effort = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
        safe_goal_mode = str(goal_mode or "auto").strip() or "auto"
        safe_cli_session_id = (
            _sanitize_audit_string(cli_session_id.strip())
            if isinstance(cli_session_id, str) and cli_session_id.strip()
            else None
        )
        safe_attachments_json = json.dumps(_sanitize_attachments(attachments), ensure_ascii=False)
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO harness_runs (
                    run_id, title, status, adapter, active_model, effort, goal_mode,
                    cli_session_id, attachments_json,
                    interaction_mode, permission_mode,
                    model_route, workspace_path, branch_name, provider_route,
                    source_chat_session_id, goal, steps_taken, max_steps,
                    goal_verified, verification_scope, input_tokens, output_tokens,
                    cloud_tokens, last_hop_input_tokens, last_hop_output_tokens,
                    latest_seq, summary, error,
                    created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL,
                          'dispatch_only', 0, 0, 0, 0, 0, 0, '', NULL, ?, ?, NULL)
                """,
                (
                    rid,
                    safe_title,
                    status,
                    safe_adapter,
                    safe_active_model,
                    safe_effort,
                    safe_goal_mode,
                    safe_cli_session_id,
                    safe_attachments_json,
                    interaction_mode,
                    permission_mode,
                    model_route,
                    workspace_path,
                    branch_name,
                    provider_route,
                    source_chat_session_id,
                    safe_goal,
                    max(0, int(max_steps)),
                    now,
                    now,
                ),
            )
            self._bump_global_seq_locked(conn)
            row = conn.execute("SELECT * FROM harness_runs WHERE run_id = ?", (rid,)).fetchone()
        assert row is not None
        return _row_to_run_dict(row)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch one ``harness_runs`` projection by ``run_id``."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM harness_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _row_to_run_dict(row) if row is not None else None

    def delete_run(self, run_id: str) -> bool:
        """Delete one ``harness_runs`` row (cascading events and checkpoints)."""
        self.ensure_schema()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM harness_runs WHERE run_id = ?", (run_id,))
            if cur.rowcount <= 0:
                return False
            self._bump_global_seq_locked(conn)
            return True

    def clear_runs(self, *, include_active: bool = False) -> list[str]:
        """Delete terminal runs (or all runs when ``include_active=True``).

        Returns the list of deleted ``run_id`` values.
        """
        self.ensure_schema()
        with self._connect() as conn:
            if include_active:
                rows = conn.execute("SELECT run_id FROM harness_runs").fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id FROM harness_runs
                    WHERE status IN ('succeeded', 'failed', 'cancelled')
                    """
                ).fetchall()
            deleted_ids = [str(r["run_id"]) for r in rows]
            if not deleted_ids:
                return []
            placeholders = ", ".join("?" for _ in deleted_ids)
            conn.execute(
                f"DELETE FROM harness_runs WHERE run_id IN ({placeholders})",  # noqa: S608
                deleted_ids,
            )
            self._bump_global_seq_locked(conn)
            return deleted_ids

    def list_runs(self, *, limit: int = 50) -> tuple[list[dict[str, Any]], int]:
        """Return ``(runs, global_seq)`` ordered by most recently updated first."""
        self.ensure_schema()
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM harness_runs ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (lim,),
            ).fetchall()
            gseq_row = conn.execute(
                "SELECT value FROM harness_meta WHERE key = 'global_seq'"
            ).fetchone()
            global_seq = int(gseq_row["value"]) if gseq_row is not None else 0
        return ([_row_to_run_dict(r) for r in rows], global_seq)

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any] | None:
        """Update allowed projection columns on ``harness_runs`` and bump ``global_seq``."""
        self.ensure_schema()
        updates: dict[str, Any] = {}
        for key, val in fields.items():
            if key not in _UPDATABLE_RUN_COLUMNS:
                raise ValueError(f"Unsupported harness_runs column: {key!r}")
            if key == "goal_verified":
                updates[key] = None if val is None else (1 if bool(val) else 0)
            elif key == "attachments":
                updates["attachments_json"] = json.dumps(
                    _sanitize_attachments(val), ensure_ascii=False
                )
            elif key == "adapter":
                updates[key] = str(val or "clea_local").strip() or "clea_local"
            elif key == "cli_session_id":
                updates[key] = (
                    _sanitize_audit_string(val.strip())
                    if isinstance(val, str) and val.strip()
                    else None
                )
            elif key in {"title", "goal", "summary", "error"} and isinstance(val, str):
                updates[key] = _sanitize_audit_string(val)
            else:
                updates[key] = val
        if not updates:
            return self.get_run(run_id)
        updates["updated_at"] = _utc_now_iso()
        cols_sql = ", ".join(f"{col} = ?" for col in updates)
        params = [*updates.values(), run_id]
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE harness_runs SET {cols_sql} WHERE run_id = ?",  # noqa: S608
                params,
            )
            if cur.rowcount == 0:
                return None
            self._bump_global_seq_locked(conn)
            row = conn.execute("SELECT * FROM harness_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _row_to_run_dict(row) if row is not None else None

    def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        item_id: str | None = None,
        event_id: str | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        """Append one monotonic event to ``harness_events`` and advance ``latest_seq``."""
        self.ensure_schema()
        eid = (event_id or "").strip() or _new_id()
        ts = occurred_at or _utc_now_iso()
        sanitized = _sanitize_payload(payload)
        payload_json = json.dumps(sanitized, default=str, ensure_ascii=False)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT latest_seq FROM harness_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown harness run_id: {run_id!r}")
            next_seq = int(row["latest_seq"]) + 1
            conn.execute(
                """
                INSERT INTO harness_events (
                    run_id, seq, event_id, item_id, event_type, occurred_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, next_seq, eid, item_id, event_type, ts, payload_json),
            )
            conn.execute(
                "UPDATE harness_runs SET latest_seq = ?, updated_at = ? WHERE run_id = ?",
                (next_seq, ts, run_id),
            )
            self._bump_global_seq_locked(conn)
        return {
            "run_id": run_id,
            "seq": next_seq,
            "event_id": eid,
            "item_id": item_id,
            "event_type": event_type,
            "occurred_at": ts,
            "payload": sanitized,
        }

    def get_events_after(
        self,
        run_id: str,
        after_sequence: int = 0,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Cursor-paged exact replay of raw append-only events strictly after ``after_sequence``."""
        self.ensure_schema()
        after_seq = max(0, int(after_sequence))
        lim = max(1, min(1_000, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM harness_events
                WHERE run_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (run_id, after_seq, lim),
            ).fetchall()
        return [_row_to_event_dict(r) for r in rows]

    def _materialize_items_locked(
        self,
        conn: sqlite3.Connection,
        run_id: str,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Materialize latest payload per ``item_id``, ordered by item creation ``first_seq``."""
        rows = conn.execute(
            """
            SELECT seq, item_id, occurred_at, payload_json
            FROM harness_events
            WHERE run_id = ? AND event_type = 'item_updated' AND item_id IS NOT NULL
            ORDER BY seq ASC
            """,
            (run_id,),
        ).fetchall()
        by_item: dict[str, tuple[int, dict[str, Any]]] = {}
        for row in rows:
            item_id = str(row["item_id"])
            seq = int(row["seq"])
            try:
                payload = json.loads(row["payload_json"])
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            item_copy = dict(payload)
            item_copy.setdefault("item_id", item_id)
            item_copy["seq"] = seq
            if item_id in by_item:
                first_seq = by_item[item_id][0]
                by_item[item_id] = (first_seq, item_copy)
            else:
                by_item[item_id] = (seq, item_copy)
        return sorted(by_item.values(), key=lambda pair: pair[0])

    def get_items_window(
        self,
        run_id: str,
        *,
        limit: int = 80,
    ) -> tuple[list[dict[str, Any]], int, bool] | None:
        """Return ``(latest_items, snapshot_seq, has_older)`` or ``None`` if run is missing."""
        res = self.get_items_window_cursor(run_id, limit=limit)
        if res is None:
            return None
        items, snapshot_seq, has_older, _ = res
        return (items, snapshot_seq, has_older)

    def get_items_window_cursor(
        self,
        run_id: str,
        *,
        limit: int = 80,
    ) -> tuple[list[dict[str, Any]], int, bool, int | None] | None:
        """Return ``(latest_items, snapshot_seq, has_older, next_before_seq)``."""
        self.ensure_schema()
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            run_row = conn.execute(
                "SELECT latest_seq FROM harness_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                return None
            snapshot_seq = int(run_row["latest_seq"])
            materialized = self._materialize_items_locked(conn, run_id)
        has_older = len(materialized) > lim
        window = materialized[-lim:] if has_older else materialized
        next_before_seq = window[0][0] if (has_older and window) else None
        return ([item for _, item in window], snapshot_seq, has_older, next_before_seq)

    def get_items_before(
        self,
        run_id: str,
        *,
        before_seq: int,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Cursor-paged older timeline items whose creation seq is strictly ``< before_seq``."""
        res = self.get_items_before_cursor(run_id, before_seq=before_seq, limit=limit)
        if res is None:
            return None
        items, has_older, _ = res
        return (items, has_older)

    def get_items_before_cursor(
        self,
        run_id: str,
        *,
        before_seq: int,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], bool, int | None] | None:
        """Return ``(older_items, has_older, next_before_seq)`` using item ``first_seq``."""
        self.ensure_schema()
        cutoff = max(0, int(before_seq))
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            run_row = conn.execute(
                "SELECT 1 FROM harness_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                return None
            materialized = self._materialize_items_locked(conn, run_id)
        older = [(first_seq, item) for first_seq, item in materialized if first_seq < cutoff]
        has_older = len(older) > lim
        page = older[-lim:] if has_older else older
        next_before_seq = page[0][0] if (has_older and page) else None
        return ([item for _, item in page], has_older, next_before_seq)

    def reconcile_orphaned_running(
        self,
        reason: str = "Interrupted by daemon shutdown",
    ) -> list[str]:
        """Mark orphaned ``running`` / ``awaiting_approval`` runs as ``failed`` on startup."""
        self.ensure_schema()
        safe_reason = _sanitize_audit_string(reason)
        now = _utc_now_iso()
        reconciled: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT run_id, latest_seq FROM harness_runs
                WHERE status IN ('running', 'awaiting_approval')
                """
            ).fetchall()
            for row in rows:
                rid = str(row["run_id"])
                next_seq = int(row["latest_seq"]) + 1
                conn.execute(
                    """
                    UPDATE harness_runs
                    SET status = 'failed',
                        goal_verified = 0,
                        error = ?,
                        summary = ?,
                        latest_seq = ?,
                        updated_at = ?,
                        finished_at = ?
                    WHERE run_id = ?
                    """,
                    (safe_reason, safe_reason, next_seq, now, now, rid),
                )
                event_payload = json.dumps(
                    {
                        "status": "failed",
                        "goal_verified": False,
                        "error": safe_reason,
                        "reconciled": True,
                    },
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    INSERT INTO harness_events (
                        run_id, seq, event_id, item_id, event_type, occurred_at, payload_json
                    ) VALUES (?, ?, ?, NULL, 'run_updated', ?, ?)
                    """,
                    (rid, next_seq, _new_id(), now, event_payload),
                )
                self._bump_global_seq_locked(conn)
                reconciled.append(rid)
        return reconciled

    def save_checkpoint(
        self,
        *,
        checkpoint_id: str,
        run_id: str,
        turn_index: int,
        from_ref: str,
        to_ref: str,
        diff_stat: str = "",
        changed_files: list[str] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist a ``harness_checkpoints`` row for a mutating workspace turn."""
        self.ensure_schema()
        ts = created_at or _utc_now_iso()
        files = [str(f) for f in (changed_files or [])]
        files_json = json.dumps(files, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO harness_checkpoints (
                    checkpoint_id, run_id, turn_index, from_ref, to_ref,
                    diff_stat, changed_files_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint_id,
                    run_id,
                    max(0, int(turn_index)),
                    str(from_ref),
                    str(to_ref),
                    str(diff_stat or ""),
                    files_json,
                    ts,
                ),
            )
            self._bump_global_seq_locked(conn)
        return {
            "checkpoint_id": checkpoint_id,
            "run_id": run_id,
            "turn_index": max(0, int(turn_index)),
            "from_ref": str(from_ref),
            "to_ref": str(to_ref),
            "diff_stat": str(diff_stat or ""),
            "changed_files": files,
            "created_at": ts,
        }

    @staticmethod
    def _row_to_checkpoint_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            files = json.loads(row["changed_files_json"])
        except Exception:
            files = []
        if not isinstance(files, list):
            files = []
        return {
            "checkpoint_id": str(row["checkpoint_id"]),
            "run_id": str(row["run_id"]),
            "turn_index": int(row["turn_index"]),
            "from_ref": str(row["from_ref"]),
            "to_ref": str(row["to_ref"]),
            "diff_stat": str(row["diff_stat"]),
            "changed_files": [str(f) for f in files],
            "created_at": str(row["created_at"]),
        }

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        """Fetch one checkpoint row by ``checkpoint_id``."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM harness_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
        return self._row_to_checkpoint_dict(row) if row is not None else None

    def list_checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        """List checkpoints for *run_id* ordered by ``turn_index`` descending (newest first)."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM harness_checkpoints
                WHERE run_id = ?
                ORDER BY turn_index DESC, created_at DESC
                """,
                (run_id,),
            ).fetchall()
        return [self._row_to_checkpoint_dict(r) for r in rows]

    def latest_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        """Return the most recent checkpoint for *run_id*, if any."""
        items = self.list_checkpoints(run_id)
        return items[0] if items else None

    def list_projects(self) -> list[dict[str, Any]]:
        """List saved Harness project workspaces ordered by most recently opened first."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM harness_projects
                ORDER BY last_opened_at DESC, rowid DESC
                """
            ).fetchall()
        return [_row_to_project_dict(r) for r in rows]

    def upsert_project(self, path: str, name: str | None = None) -> dict[str, Any]:
        """Insert or update a saved project workspace by normalized path."""
        self.ensure_schema()
        norm_path = _normalize_project_path(path)
        explicit_name = (
            _sanitize_audit_string(name.strip()) if isinstance(name, str) and name.strip() else None
        )
        if is_ssh_workspace_uri(norm_path):
            host, remote_path = parse_ssh_workspace_uri(norm_path)
            if remote_path and remote_path not in ("/", "~"):
                base = remote_path.rstrip("/").rsplit("/", 1)[-1]
                default_name = _sanitize_audit_string(f"{host}:{base}" if base else host)
            else:
                default_name = _sanitize_audit_string(host)
        else:
            default_name = _sanitize_audit_string(Path(norm_path).name or norm_path)
        now = _utc_now_iso()
        with self._connect() as conn:
            if is_ssh_workspace_uri(norm_path) or os.name != "nt":
                existing = conn.execute(
                    "SELECT * FROM harness_projects WHERE path = ?",
                    (norm_path,),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT * FROM harness_projects WHERE LOWER(path) = LOWER(?)",
                    (norm_path,),
                ).fetchone()

            if existing is not None:
                project_id = str(existing["project_id"])
                next_name = explicit_name or str(existing["name"])
                conn.execute(
                    """
                    UPDATE harness_projects
                    SET name = ?, path = ?, last_opened_at = ?
                    WHERE project_id = ?
                    """,
                    (next_name, norm_path, now, project_id),
                )
            else:
                project_id = _new_id()
                conn.execute(
                    """
                    INSERT INTO harness_projects (
                        project_id, name, path, last_opened_at, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (project_id, explicit_name or default_name, norm_path, now, now),
                )
            self._bump_global_seq_locked(conn)
            row = conn.execute(
                "SELECT * FROM harness_projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        assert row is not None
        return _row_to_project_dict(row)

    def touch_project(self, project_id: str) -> dict[str, Any] | None:
        """Refresh ``last_opened_at`` for an existing saved project."""
        self.ensure_schema()
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE harness_projects
                SET last_opened_at = ?
                WHERE project_id = ?
                """,
                (now, project_id),
            )
            if cur.rowcount == 0:
                return None
            self._bump_global_seq_locked(conn)
            row = conn.execute(
                "SELECT * FROM harness_projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return _row_to_project_dict(row) if row is not None else None

    def remove_project(self, project_id: str) -> bool:
        """Delete a saved project workspace by ``project_id``."""
        self.ensure_schema()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM harness_projects WHERE project_id = ?",
                (project_id,),
            )
            if cur.rowcount == 0:
                return False
            self._bump_global_seq_locked(conn)
            return True

    def export_trajectory_jsonl(self, run_id: str) -> str:
        """Export all persisted events for *run_id* as sanitized JSONL lines."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM harness_events WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
        lines = [json.dumps(_row_to_event_dict(r), ensure_ascii=False) for r in rows]
        return "\n".join(lines) + ("\n" if lines else "")

    def close(self) -> None:
        """Checkpoint WAL cleanly (TRUNCATE) and close the persistent SQLite handle."""
        with self._lock:
            conn = self._conn_box[0]
            self._conn_box[0] = None
            self._schema_ensured = False
            self._wal_configured = False
            if conn is not None:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception as exc:
                    logger.debug("harness.db WAL checkpoint on close failed: %s", exc)
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
