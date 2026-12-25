"""Focused deterministic regression tests for hardening fixes ported from WIP triage."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon, build_daemon, daemon_log_path
from clea.core.protocol import (
    ActivityCancelParams,
    ActivityCancelRequest,
    ActivityListRequest,
    CallStartedEvent,
    HealthPingRequest,
    McpListServersRequest,
    ResponseFrame,
    SessionNewRequest,
    SettingsGetRequest,
    VoiceStartCallParams,
    VoiceStartCallRequest,
    VoiceStateEvent,
    parse_frame,
)
from clea.mcp.host import _sanitize_audit_error
from clea.memory.consolidation import ConsolidationManager
from clea.memory.facts import FactBankReconciler
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolDefinition
from clea.surfaces.cli.main import (
    _run_memory_reconsolidate_cmd,
    _run_memory_status_cmd,
    build_parser,
)
from clea.surfaces.cli.voice import _check_daemon_ping, run_voice_doctor
from clea.tools import AuditLogger, RiskLevel, ToolRegistry
from clea.tools.extension_bridge import EXT_PROTOCOL_NAME, extension_client_subprotocols


class _EchoProvider(LLMProvider):
    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(type="text_delta", text="ok")
        yield StreamChunk(type="done")


def _read_audit_entries(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. Audit log secret/input redaction & Windows PermissionError retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_logger_redacts_typed_ui_clipboard_and_secret_values(tmp_path: Path) -> None:
    """AuditLogger.record and record_event must never persist typed/UI/clipboard or secret text."""
    audit_path = tmp_path / "logs" / "audit.jsonl"
    audit = AuditLogger(audit_path)
    registry = ToolRegistry(audit_logger=audit)

    for tool_name in ("gui_action", "ui_act", "ui_batch", "write_clipboard", "system_control"):
        registry.register(
            name=tool_name,
            description=tool_name,
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda **kw: {"ok": True},
        )

    def _failing_tool(**_kw: object) -> None:
        raise RuntimeError("Upstream failed with Authorization: Bearer super_secret_jwt_token_999")

    registry.register(
        name="connect_service",
        description="Connect service",
        risk_level=RiskLevel.READ_ONLY,
        handler=_failing_tool,
    )

    await registry.execute(
        "gui_action",
        {"action": "type_text", "text": "TOP_SECRET_TYPED_PASSWORD", "x": 120, "y": 240},
    )
    await registry.execute(
        "ui_act",
        {"ref": "e3", "action": "set_value", "value": "TOP_SECRET_UI_API_KEY"},
    )
    await registry.execute(
        "ui_batch",
        {
            "steps": [
                {"op": "gui_action", "action": "type_text", "text": "BATCH_SECRET_TEXT"},
                {"op": "act", "ref": "e4", "action": "set_value", "value": "BATCH_SECRET_VAL"},
            ]
        },
    )
    await registry.execute("write_clipboard", {"text": "CLIPBOARD_SECRET_VALUE"})
    await registry.execute("system_control", {"control": "volume", "action": "set", "value": 50})
    with pytest.raises(RuntimeError):
        await registry.execute(
            "connect_service",
            {
                "endpoint": "https://api.example.com",
                "api_key": "sk-live-secret-12345678901234567890",
                "note": "using Bearer inline_secret_bearer_42",
            },
        )
    audit.record_event(
        action="custom_admin_event",
        details={
            "status": "ok",
            "auth_token": "RAW_ADMIN_TOKEN_777",
            "message": "failed with password=RAW_INLINE_PASS",
        },
    )

    raw_audit = audit_path.read_text(encoding="utf-8")
    for secret in (
        "TOP_SECRET_TYPED_PASSWORD",
        "TOP_SECRET_UI_API_KEY",
        "BATCH_SECRET_TEXT",
        "BATCH_SECRET_VAL",
        "CLIPBOARD_SECRET_VALUE",
        "sk-live-secret-12345678901234567890",
        "inline_secret_bearer_42",
        "super_secret_jwt_token_999",
        "RAW_ADMIN_TOKEN_777",
        "RAW_INLINE_PASS",
    ):
        assert secret not in raw_audit

    entries = _read_audit_entries(audit_path)
    gui_entry = next(e for e in entries if e.get("tool") == "gui_action")
    assert gui_entry["arguments"]["action"] == "type_text"
    assert gui_entry["arguments"]["x"] == 120
    assert gui_entry["arguments"]["text"] == "[REDACTED]"

    ui_entry = next(e for e in entries if e.get("tool") == "ui_act")
    assert ui_entry["arguments"]["ref"] == "e3"
    assert ui_entry["arguments"]["value"] == "[REDACTED]"

    batch_entry = next(e for e in entries if e.get("tool") == "ui_batch")
    assert batch_entry["arguments"]["steps"][0]["text"] == "[REDACTED]"
    assert batch_entry["arguments"]["steps"][1]["value"] == "[REDACTED]"

    clip_entry = next(e for e in entries if e.get("tool") == "write_clipboard")
    assert clip_entry["arguments"]["text"] == "[REDACTED]"

    sys_entry = next(e for e in entries if e.get("tool") == "system_control")
    assert sys_entry["arguments"]["value"] == 50

    err_entry = next(e for e in entries if e.get("tool") == "connect_service")
    assert err_entry["arguments"]["api_key"] == "[REDACTED]"
    assert "[REDACTED]" in err_entry["arguments"]["note"]
    assert "[REDACTED]" in (err_entry["error"] or "")

    admin_entry = next(e for e in entries if e.get("action") == "custom_admin_event")
    assert admin_entry["details"]["status"] == "ok"
    assert admin_entry["details"]["auth_token"] == "[REDACTED]"
    assert "[REDACTED]" in admin_entry["details"]["message"]


def test_audit_logger_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AuditLogger._append_entry retries transient Windows PermissionError on log file open."""
    audit_path = tmp_path / "logs" / "audit.jsonl"
    audit = AuditLogger(audit_path)
    orig_open = Path.open
    attempts = {"count": 0}

    def _flaky_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == audit_path and attempts["count"] < 2:
            attempts["count"] += 1
            raise PermissionError("transient lock")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _flaky_open)
    monkeypatch.setattr("clea.tools.registry.time.sleep", lambda _s: None)

    audit.record_event(action="retry_ok", details={"ok": True})
    assert attempts["count"] == 2
    entries = _read_audit_entries(audit_path)
    assert len(entries) == 1
    assert entries[0]["action"] == "retry_ok"


def test_mcp_sanitize_audit_error_redacts_authorization_and_api_keys() -> None:
    """_sanitize_audit_error redacts Authorization Bearer/Basic headers, sk-, and AIza keys."""
    redacted = _sanitize_audit_error(
        "HTTP 401 Authorization: Bearer super_secret_jwt_999 "
        "Authorization: Basic dXNlcjpwYXNz "
        "sk-live-secret-12345678901234567890 "
        "AIzaSyDummyKeyValueForTesting12345678901"
    )
    assert redacted is not None
    for secret in (
        "super_secret_jwt_999",
        "dXNlcjpwYXNz",
        "sk-live-secret-12345678901234567890",
        "AIzaSyDummyKeyValueForTesting12345678901",
    ):
        assert secret not in redacted
    assert "[REDACTED]" in redacted


# ---------------------------------------------------------------------------
# 2. Per-daemon audit isolation & legacy .../memory layout normalization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_audit_log_isolation_and_legacy_memory_prune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolate audit.jsonl under memory.base_dir and prune legacy .../memory logs."""
    elsewhere_dir = tmp_path / "elsewhere_data"
    monkeypatch.setenv("CLEA_DATA_DIR", str(elsewhere_dir))

    # 1. Direct CleaDaemon with default ToolRegistry() binds audit.jsonl under memory.base_dir
    direct_dir = tmp_path / "direct_daemon"
    direct_mem = MemoryStore(base_dir=direct_dir)
    try:
        direct_daemon = CleaDaemon(
            agent=AgentLoop(
                provider=_EchoProvider(),
                registry=ToolRegistry(),
                memory=direct_mem,
            ),
            host="127.0.0.1",
            port=0,
        )
        expected_direct = (direct_dir / "logs" / "audit.jsonl").resolve()
        assert direct_daemon.agent.registry._audit.log_path == expected_direct
        assert direct_daemon.mcp_host._audit is not None
        assert direct_daemon.mcp_host._audit.log_path == expected_direct
        assert direct_daemon.task_planner._audit is not None
        assert direct_daemon.task_planner._audit.log_path == expected_direct
    finally:
        direct_mem.close()

    # 2. Explicit AuditLogger(log_path=...) is preserved by build_daemon()
    explicit_audit = (tmp_path / "explicit" / "custom_audit.jsonl").resolve()
    explicit_registry = ToolRegistry(audit_logger=AuditLogger(log_path=explicit_audit))
    explicit_mem = MemoryStore(base_dir=tmp_path / "explicit_mem")
    try:
        daemon_explicit = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_EchoProvider(),
            memory=explicit_mem,
            registry=explicit_registry,
        )
        assert daemon_explicit.agent.registry is explicit_registry
        assert daemon_explicit.agent.registry._audit.log_path == explicit_audit
    finally:
        explicit_mem.close()

    # 3. Legacy .../memory layout normalizes audit.jsonl, daemon_log_path, and startup pruning
    legacy_root = tmp_path / "legacy_root"
    legacy_audit = legacy_root / "logs" / "audit.jsonl"
    legacy_audit.parent.mkdir(parents=True, exist_ok=True)
    legacy_audit.write_text(
        json.dumps({"timestamp": "2020-01-01T00:00:00+00:00", "action": "stale_event"}) + "\n",
        encoding="utf-8",
    )
    assert (
        daemon_log_path(legacy_root / "memory") == (legacy_root / "logs" / "daemon.log").resolve()
    )
    assert not (legacy_root / "memory" / "memory.db").exists()

    legacy_mem = MemoryStore(base_dir=legacy_root / "memory")
    legacy_daemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_EchoProvider(),
        memory=legacy_mem,
    )
    assert (
        legacy_daemon.agent.registry._audit.log_path
        == (legacy_root / "logs" / "audit.jsonl").resolve()
    )
    await legacy_daemon.start()
    try:
        remaining = _read_audit_entries(legacy_audit)
        assert not any(r.get("action") == "stale_event" for r in remaining)
    finally:
        await legacy_daemon.stop()

    assert not (elsewhere_dir / "logs" / "audit.jsonl").exists()


# ---------------------------------------------------------------------------
# 3. Daemon startup rollback, shutdown handle draining, & task persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_stop_releases_all_handles_for_tempdir_cleanup() -> None:
    """Isolated E2E daemon + WebSocket + extension bridge shutdown leaves zero open handles."""

    async def _send_req(ws: Any, frame: Any) -> ResponseFrame:
        await ws.send(frame.model_dump_json())
        while True:
            parsed = parse_frame(await asyncio.wait_for(ws.recv(), timeout=3.0))
            if isinstance(parsed, ResponseFrame) and parsed.id == frame.id:
                return parsed

    for close_ws_before_stop in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            mem = MemoryStore(base_dir=Path(tmp))
            daemon = build_daemon(
                host="127.0.0.1",
                port=0,
                provider=_EchoProvider(),
                memory=mem,
            )
            await daemon.start()
            ws_open = None
            ext_ws_open = None
            try:
                assert daemon.extension_bridge is not None
                ext_ws_open = await connect(
                    f"ws://127.0.0.1:{daemon.extension_bridge.bound_port}",
                    subprotocols=extension_client_subprotocols(daemon.extension_bridge.token),  # type: ignore[arg-type]
                    additional_headers={
                        "Origin": "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                    },
                )
                assert ext_ws_open.subprotocol == EXT_PROTOCOL_NAME

                ws_open = await connect(
                    f"ws://127.0.0.1:{daemon.bound_port}",
                    subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
                )
                for req in (
                    HealthPingRequest(),
                    SettingsGetRequest(),
                    McpListServersRequest(),
                    SessionNewRequest(),
                ):
                    res = await _send_req(ws_open, req)
                    assert res.ok, res

                if close_ws_before_stop:
                    await ws_open.close()
                    ws_open = None
                    await ext_ws_open.close()
                    ext_ws_open = None
            finally:
                await daemon.stop()
                if ws_open is not None:
                    await ws_open.close()
                if ext_ws_open is not None:
                    await ext_ws_open.close()


@pytest.mark.asyncio
async def test_daemon_stop_drains_inflight_background_task_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon.stop() waits for slow background_tasks.json writes before returning."""
    write_finished_after_stop = False
    stopped = False
    orig_save = MemoryStore.save_background_tasks

    def _slow_save(self: MemoryStore, tasks: dict[str, dict[str, object]]) -> None:
        nonlocal write_finished_after_stop
        time.sleep(0.05)
        orig_save(self, tasks)
        if stopped:
            write_finished_after_stop = True

    monkeypatch.setattr(MemoryStore, "save_background_tasks", _slow_save)

    with tempfile.TemporaryDirectory() as tmp:
        mem = MemoryStore(base_dir=Path(tmp))
        daemon = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_EchoProvider(),
            memory=mem,
        )
        await daemon.start()
        try:
            daemon._schedule_record_background_task(
                task_id="slow-persist-1",
                title="Slow write",
                status="running",
                started_at="2026-01-01T00:00:00Z",
            )
            await asyncio.sleep(0.01)
        finally:
            await daemon.stop()
            stopped = True

    assert write_finished_after_stop is False


@pytest.mark.asyncio
async def test_daemon_stop_drains_inflight_fact_reconciler_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FactBankReconciler SQLite I/O runs on MemoryStore.run_io and drains before stop() returns."""

    class _FactJsonProvider(LLMProvider):
        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition] | None = None,
            system_prompt: str | None = None,
            **kwargs: Any,
        ) -> AsyncIterator[StreamChunk]:
            payload = json.dumps(
                {
                    "decisions": [
                        {
                            "operation": "ADD",
                            "category": "preference",
                            "fact_key": "theme",
                            "fact_text": "Prefers dark mode",
                        }
                    ]
                }
            )
            yield StreamChunk(type="text_delta", text=payload)
            yield StreamChunk(type="done")

    orig_exec = FactBankReconciler._execute_decisions
    stopped = False
    wrote_after_stop = False
    started_ev = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _slow_exec(self: FactBankReconciler, *args: object, **kwargs: object) -> object:
        nonlocal wrote_after_stop
        loop.call_soon_threadsafe(started_ev.set)
        time.sleep(0.12)
        res = orig_exec(self, *args, **kwargs)  # type: ignore[arg-type]
        if stopped:
            wrote_after_stop = True
        return res

    monkeypatch.setattr(FactBankReconciler, "_execute_decisions", _slow_exec)

    with tempfile.TemporaryDirectory() as tmp:
        mem = MemoryStore(base_dir=Path(tmp))
        daemon = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_FactJsonProvider(),
            memory=mem,
        )
        daemon.agent.auto_reconcile_llm = True
        await daemon.start()
        try:
            task = asyncio.create_task(
                daemon.agent.fact_reconciler.reconcile_text(
                    "I prefer dark mode",
                    source_surface="chat",
                    source_session_id="s-fact-drain",
                )
            )
            daemon._background_tasks.add(task)
            await asyncio.wait_for(started_ev.wait(), timeout=2.0)
        finally:
            await daemon.stop()
            stopped = True

    assert wrote_after_stop is False


@pytest.mark.asyncio
async def test_daemon_start_lock_first_and_bind_failure_closes_memory() -> None:
    """Duplicate daemon fails on lock before reconciling tasks; bind failure rolls back cleanly."""
    with tempfile.TemporaryDirectory() as tmp1:
        base1 = Path(tmp1)
        mem1 = MemoryStore(base_dir=base1)
        d1 = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_EchoProvider(),
            memory=mem1,
        )
        await d1.start()
        try:
            await d1._schedule_record_background_task(
                task_id="live-task-1",
                title="Active work",
                status="running",
                started_at="2026-01-01T00:00:00Z",
            )

            mem_dup = MemoryStore(base_dir=base1)
            d_dup = build_daemon(
                host="127.0.0.1",
                port=0,
                provider=_EchoProvider(),
                memory=mem_dup,
            )
            with pytest.raises(auth.DaemonAlreadyRunningError):
                await d_dup.start()
            assert mem_dup._io_executor is None
            assert mem1.load_background_tasks()["live-task-1"]["status"] == "running"

            with tempfile.TemporaryDirectory() as tmp2:
                mem2 = MemoryStore(base_dir=Path(tmp2))
                d2 = build_daemon(
                    host="127.0.0.1",
                    port=d1.bound_port,
                    provider=_EchoProvider(),
                    memory=mem2,
                )
                with pytest.raises(OSError):
                    await d2.start()
                assert mem2._io_executor is None
                assert not d2.token_file.exists()
        finally:
            await d1.stop()


@pytest.mark.asyncio
async def test_activity_cancel_updates_list_and_serializes_disk_write() -> None:
    """activity.cancel updates _recent_task_records and disk so activity.list shows cancelled."""
    with tempfile.TemporaryDirectory() as tmp:
        mem = MemoryStore(base_dir=Path(tmp))
        daemon = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_EchoProvider(),
            memory=mem,
        )
        await daemon.start()
        bg_task: asyncio.Task[None] | None = None
        try:
            bg_task = asyncio.create_task(asyncio.sleep(30))
            daemon._active_task_handles["task-cancel-1"] = bg_task
            daemon._task_metadata["task-cancel-1"] = {
                "title": "Slow background job",
                "kind": "background_task",
                "started_at": "2026-01-01T00:00:00Z",
            }
            await daemon._schedule_record_background_task(
                task_id="task-cancel-1",
                title="Slow background job",
                status="running",
                started_at="2026-01-01T00:00:00Z",
            )

            async with connect(
                f"ws://127.0.0.1:{daemon.bound_port}",
                subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
            ) as ws:
                cancel_req = ActivityCancelRequest(
                    params=ActivityCancelParams(task_id="task-cancel-1")
                )
                await ws.send(cancel_req.model_dump_json())
                while True:
                    frame = parse_frame(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    if isinstance(frame, ResponseFrame) and frame.id == cancel_req.id:
                        assert frame.ok
                        assert frame.result["status"] == "cancelled"
                        break

                list_req = ActivityListRequest()
                await ws.send(list_req.model_dump_json())
                while True:
                    frame = parse_frame(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    if isinstance(frame, ResponseFrame) and frame.id == list_req.id:
                        assert frame.ok
                        by_id = {t["task_id"]: t["status"] for t in frame.result["tasks"]}
                        assert by_id.get("task-cancel-1") == "cancelled"
                        break
        finally:
            if bg_task is not None and not bg_task.done():
                bg_task.cancel()
            await daemon.stop()


# ---------------------------------------------------------------------------
# 4. Consolidation cancellation-after-completion guard & MemoryStore locks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consolidation_cancel_during_terminal_callback_keeps_completed_state(
    tmp_path: Path,
) -> None:
    """Cancellation during final succeeded status callback must not overwrite completed state."""
    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()
    mem.append_transcript_message(session_id="sess-term-1", role="user", text="hi")
    mem.append_transcript_message(session_id="sess-term-1", role="assistant", text="hello")

    mgr = ConsolidationManager(memory=mem, provider=_EchoProvider())

    async def _cancelling_status_cb(status: str, _detail: str | None) -> None:
        if status == "succeeded":
            raise asyncio.CancelledError()

    try:
        with pytest.raises(asyncio.CancelledError):
            await mgr.consolidate_session(
                "sess-term-1",
                force=True,
                on_task_status=_cancelling_status_cb,
            )
        state = mgr.load_state()
        assert state["sessions"]["sess-term-1"]["status"] == "completed"
    finally:
        mem.close()


def test_memory_store_concurrent_voice_append_and_bg_tasks_thread_safety(
    tmp_path: Path,
) -> None:
    """Concurrent voice companion appends/prunes and background task updates never corrupt files."""
    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()
    errors: list[BaseException] = []
    now = datetime.now().astimezone()

    def _voice_worker(idx: int) -> None:
        try:
            mem.append_voice_companion_call(
                call_id=f"call-{idx}",
                entries=[("user", f"hello {idx}", now), ("assistant", f"hi {idx}", now)],
            )
            mem.prune_diagnostic_logs(max_age_days=7, max_entries=500, now=now)
        except BaseException as exc:
            errors.append(exc)

    def _bg_worker(idx: int) -> None:
        try:
            mem.record_background_task(
                task_id=f"bg-{idx}",
                title=f"Task {idx}",
                status="running",
                started_at=now.isoformat(),
            )
        except BaseException as exc:
            errors.append(exc)

    try:
        threads = [
            *(threading.Thread(target=_voice_worker, args=(i,)) for i in range(6)),
            *(threading.Thread(target=_bg_worker, args=(i,)) for i in range(6)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert errors == []
        tasks = mem.load_background_tasks()
        assert len(tasks) == 6
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 5. Voice stale-socket disconnect guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_preserves_call_when_stale_voice_socket_disconnects(tmp_path: Path) -> None:
    """Closing a stale voice WebSocket while a newer voice socket is active preserves the call."""
    daemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_EchoProvider(),
        memory=MemoryStore(base_dir=tmp_path),
    )
    await daemon.start()
    try:
        url = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(
            url,
            subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
        ) as ws_new:
            await ws_new.send(
                VoiceStateEvent(data={"state": "idle"}).model_dump_json()  # type: ignore[arg-type]
            )
            assert isinstance(
                parse_frame(await asyncio.wait_for(ws_new.recv(), timeout=2.0)),
                VoiceStateEvent,
            )

            async with connect(
                url,
                subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
            ) as ws_stale:
                await ws_stale.send(
                    VoiceStateEvent(data={"state": "idle"}).model_dump_json()  # type: ignore[arg-type]
                )
                assert isinstance(
                    parse_frame(await asyncio.wait_for(ws_stale.recv(), timeout=2.0)),
                    VoiceStateEvent,
                )
                assert isinstance(
                    parse_frame(await asyncio.wait_for(ws_new.recv(), timeout=2.0)),
                    VoiceStateEvent,
                )

                await ws_new.send(
                    VoiceStartCallRequest(
                        params=VoiceStartCallParams(trigger="wake_word")
                    ).model_dump_json()
                )
                frames = [
                    parse_frame(await asyncio.wait_for(ws_new.recv(), timeout=2.0)),
                    parse_frame(await asyncio.wait_for(ws_new.recv(), timeout=2.0)),
                ]
                assert any(isinstance(f, CallStartedEvent) for f in frames)
                assert any(isinstance(f, ResponseFrame) and f.ok for f in frames)
                assert daemon._call_state == "active"

            # ws_stale closed while ws_new remains open -> active call must remain intact
            await asyncio.sleep(0.1)
            assert daemon._call_state == "active"
    finally:
        await daemon.stop()


# ---------------------------------------------------------------------------
# 6. CLI & Voice Doctor protocol/env/help hardening
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_memory_commands_and_voice_ping_skip_broadcast_events(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI memory commands and voice doctor ping skip unsolicited BaseEvent frames until res."""
    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()
    mem.append_transcript_message(session_id="cli-recons-1", role="user", text="Quick test turn.")
    mem.append_transcript_message(session_id="cli-recons-1", role="assistant", text="Acknowledged.")
    daemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_EchoProvider(),
        memory=mem,
    )
    await daemon.start()
    try:
        ws_url = f"ws://127.0.0.1:{daemon.bound_port}"
        await _run_memory_status_cmd(ws_url=ws_url, token=daemon.token)
        assert "Clea Memory Consolidation Status" in capsys.readouterr().out

        # memory.reconsolidate broadcasts TaskStatusEvent + MemoryUpdatedEvent before response
        await _run_memory_reconsolidate_cmd("cli-recons-1", ws_url=ws_url, token=daemon.token)
        assert "Successfully reconsolidated session cli-recons-1" in capsys.readouterr().out

        ok, msg = await _check_daemon_ping(
            token=daemon.token, host="127.0.0.1", port=daemon.bound_port
        )
        assert ok is True
        assert "healthy" in msg
    finally:
        await daemon.stop()


def test_cli_parser_tolerates_invalid_env_port_and_renders_all_help(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid/empty CLEA_PORT falls back cleanly and every subcommand --help exits 0."""
    for bad_port in ("", "   ", "not-a-port", "99999", "0"):
        monkeypatch.setenv("CLEA_PORT", bad_port)
        monkeypatch.setenv("CLEA_HOST", "")
        parser = build_parser()
        args = parser.parse_args(["daemon"])
        assert args.host == "127.0.0.1"
        assert args.port == 8765

    parser = build_parser()
    for argv in (
        ["--help"],
        ["daemon", "--help"],
        ["chat", "--help"],
        ["autostart", "--help"],
        ["voice", "--help"],
        ["voice", "doctor", "--help"],
        ["voice", "test", "--help"],
        ["memory", "--help"],
        ["memory", "status", "--help"],
        ["memory", "reconsolidate", "--help"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 0, argv
        out = capsys.readouterr().out
        assert "usage:" in out, argv
        if argv == ["voice", "--help"]:
            assert "%LOCALAPPDATA%\\clea" in out


def test_voice_doctor_honors_clea_host_and_port_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_voice_doctor forwards validated CLEA_HOST/CLEA_PORT to _check_daemon_ping."""
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CLEA_HOST", "localhost")
    monkeypatch.setenv("CLEA_PORT", "8799")
    (tmp_path / "session_token").write_text("custom-port-token", encoding="utf-8")

    with (
        patch("clea.surfaces.cli.voice.list_audio_devices", return_value=[]),
        patch("clea.surfaces.cli.voice.resolve_audio_device", side_effect=RuntimeError("mocked")),
        patch(
            "clea.surfaces.cli.voice._check_daemon_ping",
            new_callable=AsyncMock,
            return_value=(True, "Daemon answered health.ping over ws://localhost:8799 (healthy)."),
        ) as mock_ping,
    ):
        run_voice_doctor()

    mock_ping.assert_awaited_once_with(
        token="custom-port-token",
        host="localhost",
        port=8799,
    )
