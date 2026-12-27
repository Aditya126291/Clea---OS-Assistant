"""Tests for HarnessEventStore schema migration, adapter/attachment fields, and projects CRUD."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from clea.core.protocol import HarnessAttachment, HarnessProject, HarnessRunSummary
from clea.harness.store import HarnessEventStore


def _create_legacy_harness_db(db_path: Path) -> None:
    """Create a pre-Phase-1 harness.db missing adapter, session, attachment, and project schemas."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE harness_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT INTO harness_meta (key, value) VALUES ('global_seq', '2');

            CREATE TABLE harness_runs (
                run_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                interaction_mode TEXT NOT NULL DEFAULT 'execute',
                permission_mode TEXT NOT NULL DEFAULT 'supervised',
                model_route TEXT NOT NULL DEFAULT 'auto',
                workspace_path TEXT,
                branch_name TEXT,
                provider_route TEXT NOT NULL DEFAULT 'local',
                source_chat_session_id TEXT,
                goal TEXT NOT NULL,
                steps_taken INTEGER NOT NULL DEFAULT 0,
                max_steps INTEGER NOT NULL DEFAULT 12,
                goal_verified INTEGER,
                verification_scope TEXT NOT NULL DEFAULT 'dispatch_only',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cloud_tokens INTEGER NOT NULL DEFAULT 0,
                latest_seq INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );

            INSERT INTO harness_runs (
                run_id, title, status, goal, created_at, updated_at
            ) VALUES (
                'legacy-run-1',
                'Legacy Run',
                'succeeded',
                'Migrate me safely',
                '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:05:00+00:00'
            );
            """
        )


class TestHarnessStoreSchemaMigration:
    def test_migrates_legacy_harness_runs_idempotently(self, tmp_path: Path) -> None:
        db_path = tmp_path / "harness.db"
        _create_legacy_harness_db(db_path)

        store = HarnessEventStore(db_path)
        try:
            store.ensure_schema()
            # Calling ensure_schema again (and across a fresh store handle) must be idempotent.
            store._schema_ensured = False
            store.ensure_schema()

            legacy = store.get_run("legacy-run-1")
            assert legacy is not None
            assert legacy["adapter"] == "clea_local"
            assert legacy["cli_session_id"] is None
            assert legacy["attachments"] == []
            # Projection dict must validate cleanly against strict HarnessRunSummary.
            validated = HarnessRunSummary.model_validate(legacy)
            assert validated.adapter == "clea_local"
            assert validated.attachments == []

            # Migrated DB accepts updates to new columns and new project inserts.
            updated = store.update_run(
                "legacy-run-1",
                adapter="claude_code",
                cli_session_id="sess-legacy-99",
                attachments=[{"name": "spec.md", "mime_type": "text/markdown", "size_bytes": 42}],
            )
            assert updated is not None
            assert updated["adapter"] == "claude_code"
            assert updated["cli_session_id"] == "sess-legacy-99"
            assert len(updated["attachments"]) == 1
            assert updated["attachments"][0]["name"] == "spec.md"
        finally:
            store.close()

        # Verify columns and harness_projects table exist on disk, and memory.db was never touched.
        assert not (tmp_path / "memory.db").exists()
        with sqlite3.connect(str(db_path)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(harness_runs)").fetchall()}
            assert {"adapter", "cli_session_id", "attachments_json"}.issubset(cols)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "harness_projects" in tables


class TestHarnessStoreAdapterAndAttachments:
    def test_create_and_update_adapter_session_and_attachments_with_redaction(
        self, tmp_path: Path
    ) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            long_preview = ("line\n" * 4000) + "tail"
            att = HarnessAttachment(
                name="notes.txt",
                path=str(tmp_path / "notes.txt"),
                mime_type="text/plain",
                size_bytes=123,
                content_preview="Authorization: Bearer secret-jwt-token-123456\nhello world",
            )
            run = store.create_run(
                goal="Audit architecture",
                adapter="codex",
                cli_session_id="thread_abc123",
                attachments=[
                    att.model_dump(),
                    {
                        "name": "huge.log",
                        "mime_type": "text/plain",
                        "size_bytes": 50000,
                        "content_preview": long_preview,
                    },
                ],
            )
            assert run["adapter"] == "codex"
            assert run["cli_session_id"] == "thread_abc123"
            assert len(run["attachments"]) == 2
            assert "secret-jwt-token-123456" not in (run["attachments"][0]["content_preview"] or "")
            assert "[REDACTED]" in (run["attachments"][0]["content_preview"] or "")
            assert len(run["attachments"][1]["content_preview"] or "") == 16000

            summary_model = HarnessRunSummary.model_validate(run)
            assert summary_model.adapter == "codex"
            assert summary_model.cli_session_id == "thread_abc123"
            assert len(summary_model.attachments) == 2

            # Update cli_session_id and attachments cleanly.
            updated = store.update_run(
                run["run_id"],
                adapter="gemini_cli",
                cli_session_id="gem-session-42",
                attachments=[
                    {
                        "name": "report.pdf",
                        "path": str(tmp_path / "report.pdf"),
                        "mime_type": "application/pdf",
                        "size_bytes": 2048,
                        "content_preview": None,
                    }
                ],
            )
            assert updated is not None
            assert updated["adapter"] == "gemini_cli"
            assert updated["cli_session_id"] == "gem-session-42"
            assert updated["attachments"] == [
                {
                    "name": "report.pdf",
                    "path": str(tmp_path / "report.pdf"),
                    "mime_type": "application/pdf",
                    "size_bytes": 2048,
                    "content_preview": None,
                }
            ]

            reloaded = store.get_run(run["run_id"])
            assert reloaded == updated
        finally:
            store.close()


class TestHarnessProjectsCrud:
    def test_project_upsert_list_touch_and_remove(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            proj_a_dir = tmp_path / "alpha-repo"
            proj_b_dir = tmp_path / "beta-repo"
            proj_a_dir.mkdir()
            proj_b_dir.mkdir()

            p_a = store.upsert_project(str(proj_a_dir))
            assert p_a["name"] == "alpha-repo"
            assert p_a["path"] == str(proj_a_dir.resolve())
            assert HarnessProject.model_validate(p_a).project_id == p_a["project_id"]

            time.sleep(0.01)
            p_b = store.upsert_project(str(proj_b_dir), name="Beta Workspace")
            assert p_b["name"] == "Beta Workspace"
            assert p_b["path"] == str(proj_b_dir.resolve())

            # Most recently opened first (Beta before Alpha).
            listed = store.list_projects()
            assert [p["project_id"] for p in listed] == [p_b["project_id"], p_a["project_id"]]

            # Upserting same path again preserves project_id/created_at and bumps last_opened_at.
            time.sleep(0.01)
            lookup_path = str(proj_a_dir).upper() if os.name == "nt" else str(proj_a_dir)
            p_a_updated = store.upsert_project(lookup_path, name="Alpha Renamed")
            assert p_a_updated["project_id"] == p_a["project_id"]
            assert p_a_updated["created_at"] == p_a["created_at"]
            assert p_a_updated["name"] == "Alpha Renamed"
            assert p_a_updated["last_opened_at"] >= p_a["last_opened_at"]

            listed_after_upsert = store.list_projects()
            assert [p["project_id"] for p in listed_after_upsert] == [
                p_a["project_id"],
                p_b["project_id"],
            ]

            # Touching Beta moves it back to the top.
            time.sleep(0.01)
            touched = store.touch_project(p_b["project_id"])
            assert touched is not None
            assert touched["last_opened_at"] >= p_b["last_opened_at"]
            assert [p["project_id"] for p in store.list_projects()] == [
                p_b["project_id"],
                p_a["project_id"],
            ]

            assert store.touch_project("nonexistent-project-id") is None

            # Removing a project deletes it cleanly and returns False on second removal.
            assert store.remove_project(p_a["project_id"]) is True
            assert store.remove_project(p_a["project_id"]) is False
            assert [p["project_id"] for p in store.list_projects()] == [p_b["project_id"]]

            with pytest.raises(ValueError, match="must not be empty"):
                store.upsert_project("   ")

            # SSH project URI persistence, default naming, exact-match upsert, and max_steps=0.
            ssh_p = store.upsert_project("ssh://devbox/home/dev/my-app")
            assert ssh_p["name"] == "devbox:my-app"
            assert ssh_p["path"] == "ssh://devbox/home/dev/my-app"
            assert HarnessProject.model_validate(ssh_p).path == "ssh://devbox/home/dev/my-app"

            ssh_root = store.upsert_project("ssh://buildbox")
            assert ssh_root["name"] == "buildbox"
            assert ssh_root["path"] == "ssh://buildbox"

            unlimited_run = store.create_run(goal="External CLI", max_steps=0)
            assert unlimited_run["max_steps"] == 0
            default_run = store.create_run(goal="Default budget")
            assert default_run["max_steps"] == 35
        finally:
            store.close()
