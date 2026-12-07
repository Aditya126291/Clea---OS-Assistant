"""Deterministic unit tests for Clea's MCP client host, config loader, and dynamic router.

Uses strictly mocked clients (zero real subprocesses, zero network/HTTP calls,
zero writes to %LOCALAPPDATA%\\clea).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import mcp_types
import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon
from clea.core.protocol import McpListServersRequest, ResponseFrame, parse_frame
from clea.mcp import (
    DEFAULT_MAX_MCP_TOOLS,
    McpClientHost,
    McpServerConfig,
    load_mcp_config,
    select_tools_for_goal,
)
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk
from clea.tools.registry import AuditLogger, ToolDefinition, ToolRegistry


class _FakeMcpClient:
    """In-memory mock matching MCP Python SDK v2 Client surface (snake_case fields)."""

    def __init__(
        self,
        pages: list[tuple[list[mcp_types.Tool], str | None]],
        *,
        call_handler: Any = None,
        connect_error: Exception | None = None,
        connect_delay: float = 0.0,
    ) -> None:
        self._pages = pages
        self._call_handler = call_handler
        self._connect_error = connect_error
        self._connect_delay = connect_delay
        self.entered = False
        self.exited = False
        self.list_calls: list[str | None] = []
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _FakeMcpClient:
        if self._connect_delay > 0:
            await asyncio.sleep(self._connect_delay)
        if self._connect_error is not None:
            raise self._connect_error
        self.entered = True
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.exited = True

    async def list_tools(self, *, cursor: str | None = None) -> mcp_types.ListToolsResult:
        self.list_calls.append(cursor)
        idx = 0 if cursor is None else int(cursor.removeprefix("page_"))
        tools, next_cursor = self._pages[idx]
        return mcp_types.ListToolsResult(tools=tools, next_cursor=next_cursor)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
    ) -> mcp_types.CallToolResult:
        args = dict(arguments or {})
        self.tool_calls.append((name, args))
        if self._call_handler is not None:
            return await self._call_handler(name, args, read_timeout_seconds)
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=f"ok:{name}")],
            is_error=False,
        )


def _make_tool(name: str, description: str, props: dict[str, Any] | None = None) -> mcp_types.Tool:
    return mcp_types.Tool(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": props or {}},
    )


class _DummyProvider(LLMProvider):
    provider_name = "dummy"

    @property
    def model_name(self) -> str:
        return "dummy-model"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ):
        yield StreamChunk(type="done")


# ---------------------------------------------------------------------------
# 1. Missing Config & Config Loading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_mcp_config_gracefully_disables_mcp_without_writing(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist" / "mcp_servers.json"
    configs = load_mcp_config(missing_path)
    assert configs == []
    assert not missing_path.exists()
    assert not missing_path.parent.exists()

    host = McpClientHost(config_path=missing_path)
    await host.start()
    assert host.is_started is True
    assert host.list_servers() == []
    assert host.list_tools() == []
    await host.stop()
    assert not missing_path.exists()


def test_load_mcp_config_supports_stdio_streamable_http_and_skips_invalid(tmp_path: Path) -> None:
    cfg_path = tmp_path / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-github"],
                        "env": {"GITHUB_TOKEN": "ghp_super_secret"},
                        "tags": ["git", "Issues", "pull_requests"],
                        "risk_tier": "reversible",
                        "enabled": True,
                    },
                    "calendar": {
                        "transport": "streamable_http",
                        "url": "https://mcp.example.local/calendar",
                        "headers": {"Authorization": "Bearer secret-jwt"},
                        "tags": ["schedule", "events"],
                        "risk_tier": "read_only",
                        "enabled": True,
                    },
                    "disabled_srv": {
                        "command": "python",
                        "args": ["-m", "some_srv"],
                        "enabled": False,
                    },
                    "broken_bad_url": {
                        "transport": "streamable_http",
                        "url": "ftp://invalid.local",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    loaded = load_mcp_config(cfg_path)
    by_name = {c.name: c for c in loaded}
    assert set(by_name.keys()) == {"github", "calendar", "disabled_srv"}
    assert by_name["github"].transport == "stdio"
    assert by_name["github"].tags == ["git", "issues", "pull_requests"]
    assert by_name["calendar"].transport == "streamable_http"
    assert by_name["calendar"].risk_tier == "read_only"
    assert by_name["disabled_srv"].enabled is False


# ---------------------------------------------------------------------------
# 2. Discovery, Caching, Namespacing, Pagination & Fault Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_host_discovery_pagination_fault_isolation_and_clean_shutdown(
    tmp_path: Path,
) -> None:
    audit = AuditLogger(log_path=tmp_path / "audit.jsonl")

    stdio_client = _FakeMcpClient(
        pages=[
            (
                [
                    _make_tool(
                        "create_issue", "Create a GitHub issue", {"title": {"type": "string"}}
                    ),
                    _make_tool("list_prs", "List open pull requests"),
                ],
                "page_1",
            ),
            (
                [_make_tool("get_repo", "Inspect repository metadata")],
                None,
            ),
        ]
    )
    http_client = _FakeMcpClient(
        pages=[
            (
                [
                    _make_tool("list_events", "List upcoming calendar events"),
                    _make_tool("create_event", "Schedule a new meeting"),
                ],
                None,
            )
        ]
    )
    broken_client = _FakeMcpClient(
        pages=[],
        connect_error=ConnectionRefusedError("unreachable server"),
    )

    clients_by_name = {
        "github": stdio_client,
        "calendar": http_client,
        "broken": broken_client,
    }

    servers = [
        McpServerConfig(
            name="github",
            transport="stdio",
            command="npx",
            args=["server-github"],
            env={"GITHUB_TOKEN": "top-secret-token"},
            tags=["git", "github", "issues"],
            risk_tier="reversible",
        ),
        McpServerConfig(
            name="calendar",
            transport="streamable_http",
            url="https://mcp.example.local/cal",
            headers={"Authorization": "Bearer top-secret-bearer"},
            tags=["calendar", "meetings"],
            risk_tier="read_only",
        ),
        McpServerConfig(
            name="broken",
            transport="streamable_http",
            url="https://unreachable.example.local/mcp",
            tags=["broken"],
        ),
        McpServerConfig(
            name="disabled",
            transport="stdio",
            command="echo",
            enabled=False,
        ),
    ]

    host = McpClientHost(
        servers=servers,
        audit_logger=audit,
        client_factory=lambda cfg: clients_by_name[cfg.name],
    )
    await host.start()

    # Fault isolation: broken server failed cleanly without blocking healthy servers
    statuses = {s["name"]: s for s in host.list_servers()}
    assert statuses["github"]["connected"] is True
    assert statuses["github"]["tool_count"] == 3
    assert statuses["calendar"]["connected"] is True
    assert statuses["calendar"]["tool_count"] == 2
    assert statuses["broken"]["connected"] is False
    assert "ConnectionRefusedError" in (statuses["broken"]["error"] or "")
    assert statuses["disabled"]["connected"] is False
    assert statuses["disabled"]["enabled"] is False

    # Secrets must never leak in status serialization
    serialized_statuses = json.dumps(host.list_servers())
    assert "top-secret-token" not in serialized_statuses
    assert "top-secret-bearer" not in serialized_statuses

    # Paginated discovery cached with server__tool namespacing
    assert stdio_client.list_calls == [None, "page_1"]
    tool_names = {t.qualified_name for t in host.list_tools()}
    assert tool_names == {
        "github__create_issue",
        "github__list_prs",
        "github__get_repo",
        "calendar__list_events",
        "calendar__create_event",
    }

    # Clean shutdown tears down all connected clients and clears cache
    await host.stop()
    assert stdio_client.exited is True
    assert http_client.exited is True
    assert host.list_tools() == []
    assert host.is_started is False


# ---------------------------------------------------------------------------
# 3. Dynamic Tool Router Bounding (<= max_tools)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_select_tools_for_goal_ranks_and_bounds_to_max_tools() -> None:
    tools_page = [
        _make_tool(f"issue_tool_{i}", f"Manage GitHub issue workflow item {i}") for i in range(20)
    ]
    other_page = [
        _make_tool("play_music", "Play music track on Spotify"),
        _make_tool("weather_forecast", "Check local weather forecast"),
    ]
    gh_client = _FakeMcpClient(pages=[(tools_page, None)])
    misc_client = _FakeMcpClient(pages=[(other_page, None)])

    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="github",
                transport="stdio",
                command="npx",
                tags=["github", "issues"],
            ),
            McpServerConfig(
                name="misc",
                transport="stdio",
                command="npx",
                tags=["music", "weather"],
            ),
        ],
        client_factory=lambda cfg: gh_client if cfg.name == "github" else misc_client,
    )
    await host.start()

    selected = host.select_tools_for_goal("create a github issue for this bug", max_tools=12)
    assert len(selected) == 12
    assert len(selected) <= DEFAULT_MAX_MCP_TOOLS
    assert all(t.server_name == "github" for t in selected)

    smaller = select_tools_for_goal("github issue", host.list_tools(), max_tools=5)
    assert len(smaller) == 5

    # Unrelated GUI goal returns zero MCP tools
    unrelated = host.select_tools_for_goal("open notepad and type hello")
    assert unrelated == []

    # Empty goal returns []
    assert host.select_tools_for_goal("") == []
    await host.stop()


# ---------------------------------------------------------------------------
# 4. Execution, Per-Call Timeout & Sanitized audit.jsonl Logging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_tool_call_success_error_timeout_and_sanitized_audit(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditLogger(log_path=audit_path)

    async def _handler(
        name: str, args: dict[str, Any], _timeout: float | None
    ) -> mcp_types.CallToolResult:
        if name == "slow_op":
            await asyncio.sleep(5.0)
            return mcp_types.CallToolResult(content=[], is_error=False)
        if name == "fail_op":
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="Permission denied")],
                is_error=True,
            )
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="Issue #42 created")],
            structured_content={"issue_number": 42},
            is_error=False,
        )

    client = _FakeMcpClient(
        pages=[
            (
                [
                    _make_tool("create_issue", "Create an issue"),
                    _make_tool("fail_op", "Always returns error"),
                    _make_tool("slow_op", "Times out"),
                ],
                None,
            )
        ],
        call_handler=_handler,
    )

    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="tracker",
                transport="stdio",
                command="mock",
                call_timeout_seconds=0.1,
            )
        ],
        audit_logger=audit,
        client_factory=lambda _cfg: client,
    )
    await host.start()

    # 1. Success call with sensitive argument value that MUST NOT be logged
    ok_res = await host.call_tool(
        "tracker__create_issue",
        {"title": "Bug", "api_secret": "SUPER_SECRET_PASSWORD_999"},
    )
    assert ok_res["ok"] is True
    assert ok_res["goal_verified"] is True
    assert ok_res["verification_scope"] == "mcp"
    assert ok_res["content"] == "Issue #42 created"
    assert ok_res["structured_content"] == {"issue_number": 42}

    # 2. Server-returned is_error=True
    err_res = await host.call_tool("tracker__fail_op", {})
    assert err_res["ok"] is False
    assert err_res["is_error"] is True
    assert err_res["goal_verified"] is False
    assert "Permission denied" in (err_res.get("error") or "")

    # 3. Per-call timeout
    to_res = await host.call_tool("tracker__slow_op", {}, timeout=0.05)
    assert to_res["ok"] is False
    assert to_res["error"] == "mcp_tool_timeout"
    assert to_res["goal_verified"] is False

    # 4. Sanitized audit.jsonl checks
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert "SUPER_SECRET_PASSWORD_999" not in raw_audit
    lines = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
    mcp_entries = [e for e in lines if e.get("action") == "mcp_tool_call"]
    assert len(mcp_entries) == 3
    assert mcp_entries[0]["details"]["server"] == "tracker"
    assert mcp_entries[0]["details"]["tool"] == "create_issue"
    assert mcp_entries[0]["details"]["ok"] is True
    assert isinstance(mcp_entries[0]["details"]["duration_ms"], int)
    assert mcp_entries[1]["details"]["ok"] is False
    assert mcp_entries[2]["details"]["error"] == "mcp_tool_timeout"

    await host.stop()


# ---------------------------------------------------------------------------
# 5. Daemon WebSocket RPC: mcp.list_servers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_mcp_list_servers_rpc(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_DummyProvider(), registry=registry, memory=memory)

    fake_client = _FakeMcpClient(
        pages=[([_make_tool("search_docs", "Search internal documentation")], None)]
    )
    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="docs",
                transport="streamable_http",
                url="https://docs.example.local/mcp",
                tags=["docs", "knowledge"],
                risk_tier="read_only",
            )
        ],
        audit_logger=registry._audit,
        client_factory=lambda _cfg: fake_client,
    )

    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token="test-mcp-token",
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        extension_bridge_port=None,
        mcp_host=host,
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(uri, subprotocols=auth.client_subprotocols("test-mcp-token")) as ws:
            req = McpListServersRequest()
            await ws.send(req.model_dump_json())
            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            frame = parse_frame(raw)
            assert isinstance(frame, ResponseFrame)
            assert frame.ok is True
            assert frame.result["total_tools"] == 1
            assert len(frame.result["servers"]) == 1
            srv = frame.result["servers"][0]
            assert srv["name"] == "docs"
            assert srv["connected"] is True
            assert srv["tool_count"] == 1
            assert srv["risk_tier"] == "read_only"
    finally:
        await daemon.stop()
    assert fake_client.exited is True
