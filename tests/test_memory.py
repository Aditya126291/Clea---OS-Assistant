"""Tests for the Markdown memory store."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from clea.memory import MemoryStore, default_data_dir


def test_default_data_dir_is_outside_repo() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    data_dir = default_data_dir()
    assert not data_dir.is_relative_to(repo_root)


def test_long_term_and_daily_markdown_persistence(tmp_path: Path) -> None:
    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()

    assert store.long_term_path.exists()
    assert "Clea Long-Term Memory" in store.read_long_term()

    store.write_long_term("# Memory\n\n- User prefers concise answers.\n")
    assert "concise answers" in store.read_long_term()

    ts = datetime(2026, 11, 12, 16, 30, 0, tzinfo=UTC)
    log_path = store.append_daily_turn(
        session_id="abc123",
        user_text="What time is it?",
        assistant_text="It is 16:30 UTC.",
        now=ts,
    )
    assert log_path == tmp_path / "memory" / "2026-11-12.md"
    assert log_path.exists()

    store.append_daily_turn(
        session_id="abc123",
        user_text="Thanks!",
        assistant_text="You're welcome.",
        now=ts,
    )

    daily_content = store.read_daily(ts.date())
    assert "# Daily Log — 2026-11-12" in daily_content
    assert "**User:** What time is it?" in daily_content
    assert "**Clea:** It is 16:30 UTC." in daily_content
    assert "**User:** Thanks!" in daily_content
    assert "**Clea:** You're welcome." in daily_content


def test_list_days_and_conversations_and_traversal_guard(tmp_path: Path) -> None:
    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    (store.memory_dir / "notes.md").write_text("ignore me", encoding="utf-8")

    day1 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    day2 = datetime(2026, 11, 12, 14, 15, tzinfo=UTC)
    store.append_daily_turn(
        session_id="sess_a", user_text="First question", assistant_text="First answer", now=day1
    )
    store.append_daily_turn(
        session_id="sess_a", user_text="Follow up", assistant_text="Second answer", now=day1
    )
    store.append_daily_turn(
        session_id="sess_b", user_text="Another day", assistant_text="Hi there", now=day2
    )

    assert store.list_days() == ["2026-11-12", "2026-11-10"]
    assert "First question" in store.read_daily_on("2026-11-10")

    with pytest.raises(ValueError, match="Invalid date"):
        store.read_daily_on("../MEMORY")

    conversations = store.list_conversations()
    assert [(c["date"], c["session_id"], c["turns"]) for c in conversations] == [
        ("2026-11-12", "sess_b", 1),
        ("2026-11-10", "sess_a", 2),
    ]
    assert conversations[1]["title"] == "First question"

    turns = store.get_conversation("2026-11-10", "sess_a")
    assert len(turns) == 2
    assert turns[0]["user"] == "First question"
    assert turns[0]["assistant"] == "First answer"
    assert turns[1]["user"] == "Follow up"
    assert store.get_conversation("2026-11-10", "missing") == []


def test_delete_last_conversation_prunes_daily_log_and_prevents_resurrection(
    tmp_path: Path,
) -> None:
    """Deleting the last conversation with delete_episodes=False must prune daily logs,
    preserve episodes/FTS5/embeddings, support clean undo, and never resurrect after purge."""
    store = MemoryStore(
        base_dir=tmp_path,
        embed_fn=lambda text: [1.0, 0.0, 0.0] if text else [0.0, 0.0, 0.0],
    )
    store.ensure_initialized()

    ts = datetime(2026, 12, 24, 19, 26, 38, tzinfo=UTC)
    sid = "9a26932616194599a6b14973c3eeb0c1"
    store.append_daily_turn(
        session_id=sid,
        user_text="Open a new tab in Chrome, go to docs",
        assistant_text="Opened Chrome.\n\n## Details\n- Navigated cleanly.",
        now=ts,
    )
    store.append_episode(
        session_id=sid,
        summary="User opened a Chrome tab and navigated to docs.",
        now=ts,
    )

    assert len(store.list_conversations()) == 1
    assert store.list_days() == ["2026-12-24"]
    assert store.embedding_store.get_vector(f"episode:{sid}") is not None
    assert store.search_episodic_memory("Chrome")

    # Delete with delete_episodes=False
    store.delete_transcript(sid, delete_episodes=False)

    # Conversations list MUST return [] (no daily-log fallback resurrection)
    assert store.list_conversations() == []
    assert store.get_conversation("2026-12-24", sid) == []
    # Daily log became empty/header-only and was cleanly removed
    assert store.list_days() == []
    assert not (store.memory_dir / "2026-12-24.md").exists()
    # Daily-log undo backup exists in trash
    assert (store.trash_dir / f"{sid}.daily.json").exists()

    # Episode summary, SQLite FTS5, and embedding MUST stay intact
    assert any(ep["session_id"] == sid for ep in store.get_recent_episodes())
    assert store.search_episodic_memory("Chrome")
    assert store.embedding_store.get_vector(f"episode:{sid}") is not None

    # Undo restores both .jsonl transcript and daily-log block cleanly
    restored = store.undo_delete_transcript(sid)
    assert restored == [sid]
    assert store.transcript_path(sid).exists()
    assert len(store.list_conversations()) == 1
    assert store.list_days() == ["2026-12-24"]
    restored_daily = store.read_daily_on("2026-12-24")
    assert f"(session `{sid}`)" in restored_daily
    assert "Open a new tab in Chrome, go to docs" in restored_daily
    assert "## Details" in restored_daily
    assert not (store.trash_dir / f"{sid}.daily.json").exists()

    # Delete again and purge trash permanently
    store.delete_transcript(sid, delete_episodes=False)
    purged = store.purge_trash(min_age_seconds=0.0)
    assert purged == 1
    assert not (store.trash_dir / f"{sid}.jsonl").exists()
    assert not (store.trash_dir / f"{sid}.meta.json").exists()
    assert not (store.trash_dir / f"{sid}.daily.json").exists()

    # Even if a stale daily log existed on disk after purge, daemon restart
    # (new MemoryStore + ensure_initialized + migrate_legacy_daily_logs) must NEVER recreate .jsonl
    (store.memory_dir / "2026-12-24.md").write_text(
        f"# Daily Log — 2026-12-24\n\n"
        f"## 19:26:38 UTC (session `{sid}`)\n\n"
        f"**User:** Stale\n\n"
        f"**Clea:** Ghost\n",
        encoding="utf-8",
    )
    restarted = MemoryStore(base_dir=tmp_path)
    restarted.ensure_initialized()
    assert restarted.migrate_legacy_daily_logs() == {"migrated_sessions": 0, "migrated_files": 0}
    assert not restarted.transcript_path(sid).exists()
    assert restarted.list_conversations() == []


def test_daily_log_pruning_preserves_other_sessions_prefix_siblings_and_notes(
    tmp_path: Path,
) -> None:
    """Pruning must match exact session_id across multiple days, preserve notes/other sessions,
    and support delete_all_transcripts + wildcard undo cleanly."""
    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()

    day1 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
    day2 = datetime(2026, 12, 25, 11, 0, 0, tzinfo=UTC)

    # Pre-seed day1 with a custom note in the preamble
    day1_path = store.daily_log_path(day1.date())
    day1_path.write_text(
        "# Daily Log — 2026-12-24\n\nPersonal note: keep me safe.\n",
        encoding="utf-8",
    )

    store.append_daily_turn(
        session_id="sess1", user_text="Turn 1 for sess1", assistant_text="Reply 1", now=day1
    )
    store.append_daily_turn(
        session_id="sess10", user_text="Turn for sess10", assistant_text="Reply 10", now=day1
    )
    store.append_daily_turn(
        session_id="sess1", user_text="Turn 2 for sess1", assistant_text="Reply 2", now=day1
    )
    store.append_daily_turn(
        session_id="sess1", user_text="Day 2 turn for sess1", assistant_text="Day 2 reply", now=day2
    )

    # Delete sess1 only
    store.delete_transcript("sess1", delete_episodes=False)

    # Day 2 had only sess1 -> unlinked cleanly
    assert not store.daily_log_path(day2.date()).exists()
    # Day 1 keeps custom note and exact sibling sess10, with zero trace of sess1
    day1_after = store.read_daily(day1.date())
    assert "Personal note: keep me safe." in day1_after
    assert "(session `sess10`)" in day1_after
    assert "Turn for sess10" in day1_after
    assert "(session `sess1`)" not in day1_after
    assert "Turn 1 for sess1" not in day1_after
    assert "Turn 2 for sess1" not in day1_after

    # Undo sess1 restores both days cleanly without harming sess10 or note
    assert store.undo_delete_transcript("sess1") == ["sess1"]
    assert store.daily_log_path(day2.date()).exists()
    assert "Day 2 turn for sess1" in store.read_daily(day2.date())
    day1_restored = store.read_daily(day1.date())
    assert "Personal note: keep me safe." in day1_restored
    assert "(session `sess10`)" in day1_restored
    assert "Turn 1 for sess1" in day1_restored
    assert "Turn 2 for sess1" in day1_restored

    # delete_all_transcripts prunes all sessions, keeps custom preamble note cleanly
    assert store.delete_all_transcripts() == 2
    assert store.list_conversations() == []
    assert not store.daily_log_path(day2.date()).exists()
    assert store.read_daily(day1.date()) == (
        "# Daily Log — 2026-12-24\n\nPersonal note: keep me safe.\n"
    )

    # Wildcard undo restores everything
    restored_all = store.undo_delete_transcript("*")
    assert set(restored_all) == {"sess1", "sess10"}
    assert len(store.list_conversations()) == 2
    assert "(session `sess10`)" in store.read_daily(day1.date())
    assert "(session `sess1`)" in store.read_daily(day1.date())
    assert "(session `sess1`)" in store.read_daily(day2.date())


def test_upgrade_existing_empty_transcripts_dir_does_not_resurrect_daily_logs(
    tmp_path: Path,
) -> None:
    """Upgrading an existing store where logs/transcripts/ already exists (empty after prior delete)
    and no migration marker exists yet must mark migration complete without resurrecting."""
    (tmp_path / "logs" / "transcripts").mkdir(parents=True)
    (tmp_path / "memory").mkdir(parents=True)
    (tmp_path / "memory" / "2026-12-24.md").write_text(
        "# Daily Log — 2026-12-24\n\n"
        "## 19:26:38 UTC (session `deleted_before_fix`)\n\n"
        "**User:** Old deleted chat\n\n"
        "**Clea:** Old reply\n",
        encoding="utf-8",
    )

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()

    assert store.legacy_migration_marker_path.exists()
    assert list(store.transcripts_dir.glob("*.jsonl")) == []
    assert store.list_conversations() == []


def test_true_legacy_store_without_transcripts_dir_migrates_once_only(tmp_path: Path) -> None:
    """A genuine pre-transcripts store (no logs/transcripts/) migrates once, then never again."""
    (tmp_path / "memory").mkdir(parents=True)
    (tmp_path / "memory" / "2026-11-10.md").write_text(
        "# Daily Log — 2026-11-10\n\n"
        "## 10:15:00 UTC (session `legacy_only`)\n\n"
        "**User:** Legacy question\n\n"
        "**Clea:** Legacy answer\n",
        encoding="utf-8",
    )

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    assert store.legacy_migration_marker_path.exists()
    assert store.transcript_path("legacy_only").exists()
    assert len(store.list_conversations()) == 1

    # Deleting and purging does not resurrect on subsequent restart
    store.delete_transcript("legacy_only", delete_episodes=False)
    store.purge_trash(min_age_seconds=0.0)

    store2 = MemoryStore(base_dir=tmp_path)
    store2.ensure_initialized()
    assert store2.list_conversations() == []
    assert not store2.transcript_path("legacy_only").exists()


def test_concurrent_append_daily_turn_and_delete_transcript_preserves_active_turns(
    tmp_path: Path,
) -> None:
    """Concurrent append_daily_turn and delete_transcript on one day file must not lose turns."""
    import threading

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    ts = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    for i in range(25):
        store.append_daily_turn(
            session_id=f"del_{i}",
            user_text=f"delete me {i}",
            assistant_text=f"ok {i}",
            now=ts,
        )

    errors: list[tuple[str, int, str]] = []

    def writer() -> None:
        for i in range(25):
            try:
                store.append_daily_turn(
                    session_id="keep_sess",
                    user_text=f"keep turn {i}",
                    assistant_text=f"kept {i}",
                    now=ts,
                )
            except Exception as exc:  # pragma: no cover - assertion catches failure
                errors.append(("writer", i, repr(exc)))

    def deleter() -> None:
        for i in range(25):
            try:
                store.delete_transcript(f"del_{i}")
            except Exception as exc:  # pragma: no cover - assertion catches failure
                errors.append(("deleter", i, repr(exc)))

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=deleter)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    daily = store.read_daily_on("2026-12-24")
    assert errors == []
    for i in range(25):
        assert f"keep turn {i}" in daily
        assert f"(session `del_{i}`)" not in daily
    store.close()


def test_undo_daily_log_restore_ignores_quoted_substring_and_purge_cleans_orphans(
    tmp_path: Path,
) -> None:
    """Undo must restore a session block even if another session quotes its text as a substring,
    en-dash-only headers must be unlinked cleanly, and purge_trash must clean orphan sidecars."""
    from clea.memory.store import _HEADING_RE

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    ts = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    store.append_daily_turn(
        session_id="sess_a",
        user_text="Alpha question",
        assistant_text="Alpha answer",
        now=ts,
    )
    a_block = store.read_daily_on("2026-12-24").split("# Daily Log — 2026-12-24\n\n", 1)[1].strip()
    store.append_daily_turn(
        session_id="sess_c",
        user_text="Contains raw text",
        assistant_text=f"Prefix {a_block}",
        now=ts,
    )

    store.delete_transcript("sess_a")
    assert [m.group("sid") for m in _HEADING_RE.finditer(store.read_daily_on("2026-12-24"))] == [
        "sess_c"
    ]

    store.undo_delete_transcript("sess_a")
    sids_after_undo = [
        m.group("sid") for m in _HEADING_RE.finditer(store.read_daily_on("2026-12-24"))
    ]
    assert sids_after_undo == ["sess_c", "sess_a"]

    # En-dash header becomes empty after pruning -> file unlinked cleanly
    day_endash = store.memory_dir / "2026-12-25.md"
    day_endash.write_text("# Daily Log \u2013 2026-12-25\n", encoding="utf-8")
    store.append_daily_turn(
        session_id="sess_endash",
        user_text="Solo",
        assistant_text="Done",
        now=datetime(2026, 12, 25, 11, 0, 0, tzinfo=UTC),
    )
    store.delete_transcript("sess_endash")
    assert not day_endash.exists()

    # Orphaned .daily.json sidecar in trash is cleaned up by purge_trash
    orphan = store.trash_dir / "orphan_sess.daily.json"
    orphan.write_text('{"session_id": "orphan_sess", "days": {}}', encoding="utf-8")
    store.purge_trash(min_age_seconds=0.0)
    assert not orphan.exists()
    store.close()
