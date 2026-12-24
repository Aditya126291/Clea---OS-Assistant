"""Fault-isolated MCP client host running inside ``CleaDaemon``.

Connects to configured ``stdio`` and Streamable HTTP MCP servers via the official
MCP Python SDK v2 (``mcp.Client(..., mode="auto")``), discovers & caches tools
under ``<server_name>__<tool_name>``, executes tool calls with bounded timeouts,
records sanitized ``audit.jsonl`` entries (never logging raw secrets/arguments),
and tears down transports cleanly on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import Client as McpSdkClient
from mcp import StdioServerParameters
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from clea.mcp.config import McpRiskTier, McpServerConfig, load_mcp_config
from clea.mcp.router import DEFAULT_MAX_MCP_TOOLS, select_tools_for_goal
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition

logger = logging.getLogger(__name__)

_MAX_PAGINATION_PAGES = 20
_DEFAULT_STOP_TIMEOUT_S = 5.0
_MAX_AUDIT_ERROR_LEN = 200
_SECRET_VALUE_RE = re.compile(
    r"(?i)("
    r"authorization\s*[:=]\s*(?:bearer|basic|token)\s+\S+"
    r"|bearer\s+[a-z0-9._\-+/=]+"
    r"|(?:api[_-]?key|token|secret|password|passwd|authorization)\s*[:=]\s*\S+"
    r"|\bsk-[a-z0-9_\-]{20,}\b"
    r"|\baiza[0-9a-z_\-]{35,}\b"
    r")"
)


def _sanitize_audit_error(error: str | None) -> str | None:
    """Strip potential secrets/tokens and cap length before writing to audit.jsonl."""
    if not error:
        return None
    collapsed = " ".join(str(error).split())
    redacted = _SECRET_VALUE_RE.sub("[REDACTED]", collapsed)
    if len(redacted) > _MAX_AUDIT_ERROR_LEN:
        return redacted[: _MAX_AUDIT_ERROR_LEN - 3] + "..."
    return redacted


def _risk_tier_to_level(tier: McpRiskTier) -> RiskLevel:
    if tier == "read_only":
        return RiskLevel.READ_ONLY
    if tier == "mutating":
        return RiskLevel.REVERSIBLE
    return RiskLevel.REVERSIBLE


@dataclass(frozen=True, slots=True)
class McpToolInfo:
    """Cached descriptor for a tool discovered from an MCP server."""

    qualified_name: str
    server_name: str
    tool_name: str
    description: str = ""
    input_schema: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    title: str = ""
    tags: tuple[str, ...] = ()
    risk_tier: McpRiskTier = "reversible"

    def to_tool_definition(self) -> ToolDefinition:
        """Convert to a Clea ``ToolDefinition`` for ``TaskPlanner`` (never Gemini Live)."""
        schema = dict(self.input_schema) if isinstance(self.input_schema, dict) else {}
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": schema.get("properties", {})}
        desc = self.description or self.title or f"MCP tool {self.tool_name} on {self.server_name}"
        return ToolDefinition(
            name=self.qualified_name,
            description=f"[MCP:{self.server_name}] {desc}",
            input_schema=schema,
            risk_level=_risk_tier_to_level(self.risk_tier),
            auto_approve=self.risk_tier != "mutating",
        )


@dataclass(slots=True)
class McpServerStatus:
    """Runtime status snapshot for one configured MCP server (no secrets)."""

    name: str
    transport: str
    enabled: bool
    connected: bool = False
    tool_count: int = 0
    tags: list[str] = field(default_factory=list)
    risk_tier: McpRiskTier = "reversible"
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "connected": self.connected,
            "tool_count": self.tool_count,
            "tags": list(self.tags),
            "risk_tier": self.risk_tier,
            "error": self.error,
        }


@dataclass(slots=True)
class _ServerRuntime:
    config: McpServerConfig
    status: McpServerStatus
    client: Any = None
    session_task: asyncio.Task[None] | None = None
    stop_event: asyncio.Event | None = None
    connect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


ClientFactory = Callable[[McpServerConfig], Awaitable[Any] | Any]


def _extract_content_text(content: Any) -> str:
    """Extract compact readable text from MCP CallToolResult.content blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)):
        return str(content)
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
            elif block.get("type") == "resource" and isinstance(block.get("resource"), dict):
                res_text = block["resource"].get("text")
                if isinstance(res_text, str) and res_text:
                    parts.append(res_text)
        else:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text:
                parts.append(text)
            else:
                res = getattr(block, "resource", None)
                res_text = getattr(res, "text", None) if res is not None else None
                if isinstance(res_text, str) and res_text:
                    parts.append(res_text)
    return "\n".join(parts)


class McpClientHost:
    """Manages fault-isolated MCP server sessions, tool discovery, routing, and execution."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        data_dir: Path | None = None,
        servers: Sequence[McpServerConfig] | None = None,
        audit_logger: AuditLogger | None = None,
        client_factory: ClientFactory | None = None,
        default_connect_timeout: float = 10.0,
        default_call_timeout: float = 30.0,
    ) -> None:
        self._config_path = config_path
        self._data_dir = data_dir
        self._explicit_servers = list(servers) if servers is not None else None
        self._audit = audit_logger
        self._client_factory = client_factory
        self._default_connect_timeout = max(0.1, float(default_connect_timeout))
        self._default_call_timeout = max(0.1, float(default_call_timeout))

        self._runtimes: dict[str, _ServerRuntime] = {}
        self._tools: dict[str, McpToolInfo] = {}
        self._tools_tuple: tuple[McpToolInfo, ...] = ()
        self._tool_defs_cache: dict[str, ToolDefinition] = {}
        self._started: bool = False

    @property
    def is_started(self) -> bool:
        return self._started

    def _audit_mcp_call(
        self,
        *,
        server: str,
        tool: str,
        duration_ms: int,
        ok: bool,
        error: str | None = None,
    ) -> None:
        """Record a sanitized ``mcp_tool_call`` audit entry (never logging raw arguments)."""
        if self._audit is None:
            return
        try:
            self._audit.record_event(
                action="mcp_tool_call",
                details={
                    "server": server,
                    "tool": tool,
                    "duration_ms": duration_ms,
                    "ok": ok,
                    "error": _sanitize_audit_error(error),
                },
            )
        except Exception as exc:
            logger.debug("Failed to write MCP audit entry: %s", exc)

    async def _open_sdk_client(
        self,
        cfg: McpServerConfig,
        exit_stack: AsyncExitStack,
    ) -> Any:
        """Open a real MCP v2 ``Client`` (``mode='auto'``) or custom injected client."""
        if self._client_factory is not None:
            created = self._client_factory(cfg)
            if inspect.isawaitable(created):
                created = await created
            if hasattr(created, "__aenter__"):
                return await exit_stack.enter_async_context(created)
            return created

        timeout_s = cfg.call_timeout_seconds or self._default_call_timeout
        if cfg.transport == "stdio":
            params = StdioServerParameters(
                command=cfg.command or "",
                args=list(cfg.args),
                env=dict(cfg.env) if cfg.env is not None else None,
                cwd=cfg.cwd,
            )
            client = McpSdkClient(
                params,
                mode="auto",
                read_timeout_seconds=timeout_s,
            )
            return await exit_stack.enter_async_context(client)

        if cfg.transport == "streamable_http":
            url = cfg.url or ""
            if cfg.headers:
                http_client = create_mcp_http_client(headers=dict(cfg.headers))
                await exit_stack.enter_async_context(http_client)
                transport = streamable_http_client(url, http_client=http_client)
                client = McpSdkClient(
                    transport,
                    mode="auto",
                    read_timeout_seconds=timeout_s,
                )
            else:
                client = McpSdkClient(
                    url,
                    mode="auto",
                    read_timeout_seconds=timeout_s,
                )
            return await exit_stack.enter_async_context(client)

        raise ValueError(f"Unsupported MCP transport: {cfg.transport!r}")

    async def _discover_server_tools(self, cfg: McpServerConfig, client: Any) -> list[McpToolInfo]:
        """Walk paginated ``list_tools`` on an open MCP v2 client."""
        discovered: list[McpToolInfo] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(_MAX_PAGINATION_PAGES):
            if cursor is not None:
                listing = await client.list_tools(cursor=cursor)
            else:
                listing = await client.list_tools()

            raw_tools = getattr(listing, "tools", None)
            if raw_tools is None and isinstance(listing, dict):
                raw_tools = listing.get("tools") or []
            for raw_tool in raw_tools or []:
                if isinstance(raw_tool, dict):
                    t_name = str(raw_tool.get("name") or "").strip()
                    t_desc = str(raw_tool.get("description") or "").strip()
                    t_title = str(raw_tool.get("title") or "").strip()
                    t_schema = raw_tool.get("input_schema") or raw_tool.get("inputSchema") or {}
                else:
                    t_name = str(getattr(raw_tool, "name", "") or "").strip()
                    t_desc = str(getattr(raw_tool, "description", "") or "").strip()
                    t_title = str(getattr(raw_tool, "title", "") or "").strip()
                    t_schema = (
                        getattr(raw_tool, "input_schema", None)
                        or getattr(raw_tool, "inputSchema", None)
                        or {}
                    )
                if not t_name:
                    continue
                qualified = f"{cfg.name}__{t_name}"
                discovered.append(
                    McpToolInfo(
                        qualified_name=qualified,
                        server_name=cfg.name,
                        tool_name=t_name,
                        description=t_desc,
                        input_schema=dict(t_schema) if isinstance(t_schema, dict) else {},
                        title=t_title,
                        tags=tuple(cfg.tags),
                        risk_tier=cfg.risk_tier,
                    )
                )

            next_cursor = (
                listing.get("next_cursor") or listing.get("nextCursor")
                if isinstance(listing, dict)
                else getattr(listing, "next_cursor", None)
            )
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)

        return discovered

    async def _connect_runtime(self, runtime: _ServerRuntime) -> bool:
        """Connect a single server runtime inside a dedicated owner task for AnyIO task affinity.

        MCP Python SDK v2 enters anyio task groups / cancel scopes inside ``Client.__aenter__``.
        Entering and exiting the ``AsyncExitStack`` inside the SAME long-lived asyncio Task
        guarantees clean shutdown without ``RuntimeError: Attempted to exit cancel scope in a
        different task than it was entered in``.
        """
        cfg = runtime.config
        if not cfg.enabled:
            return False

        async with runtime.connect_lock:
            if (
                runtime.status.connected
                and runtime.client is not None
                and runtime.session_task is not None
                and not runtime.session_task.done()
            ):
                return True

            timeout_s = cfg.connect_timeout_seconds or self._default_connect_timeout
            loop = asyncio.get_running_loop()
            ready_future: asyncio.Future[tuple[Any, list[McpToolInfo]]] = loop.create_future()
            stop_event = asyncio.Event()

            async def _session_owner() -> None:
                exit_stack = AsyncExitStack()
                try:
                    client = await self._open_sdk_client(cfg, exit_stack)
                    tools = await self._discover_server_tools(cfg, client)
                    if not ready_future.done():
                        ready_future.set_result((client, tools))
                    await stop_event.wait()
                except asyncio.CancelledError:
                    if not ready_future.done():
                        ready_future.cancel()
                except Exception as exc:
                    if not ready_future.done():
                        ready_future.set_exception(exc)
                finally:
                    try:
                        await exit_stack.aclose()
                    except BaseException as close_exc:
                        logger.debug(
                            "MCP server '%s' transport close raised %s: %s",
                            cfg.name,
                            type(close_exc).__name__,
                            close_exc,
                        )

            owner_task = asyncio.create_task(
                _session_owner(),
                name=f"mcp-session-{cfg.name}",
            )

            try:
                client, tools = await asyncio.wait_for(
                    asyncio.shield(ready_future),
                    timeout=timeout_s,
                )
            except Exception as exc:
                stop_event.set()
                if not owner_task.done():
                    owner_task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        owner_task,
                        timeout=min(timeout_s, _DEFAULT_STOP_TIMEOUT_S),
                    )
                err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                runtime.client = None
                runtime.session_task = None
                runtime.stop_event = None
                runtime.status.connected = False
                runtime.status.tool_count = 0
                runtime.status.error = err_msg
                logger.warning("MCP server '%s' failed to connect: %s", cfg.name, err_msg)
                return False

            runtime.client = client
            runtime.session_task = owner_task
            runtime.stop_event = stop_event
            runtime.status.connected = True
            runtime.status.tool_count = len(tools)
            runtime.status.error = None
            for info in tools:
                self._tools[info.qualified_name] = info
                self._tool_defs_cache[info.qualified_name] = info.to_tool_definition()
            self._tools_tuple = tuple(self._tools.values())
            logger.info(
                "MCP server '%s' (%s) connected with %d tool(s).",
                cfg.name,
                cfg.transport,
                len(tools),
            )
            return True

    async def start(self) -> None:
        """Load configured servers and connect enabled non-lazy servers fault-isolated."""
        if self._started:
            return
        self._started = True

        configs = (
            list(self._explicit_servers)
            if self._explicit_servers is not None
            else load_mcp_config(self._config_path, data_dir=self._data_dir)
        )
        self._runtimes.clear()
        self._tools.clear()
        self._tools_tuple = ()
        self._tool_defs_cache.clear()

        for cfg in configs:
            status = McpServerStatus(
                name=cfg.name,
                transport=cfg.transport,
                enabled=cfg.enabled,
                connected=False,
                tool_count=0,
                tags=list(cfg.tags),
                risk_tier=cfg.risk_tier,
                error=None,
            )
            self._runtimes[cfg.name] = _ServerRuntime(config=cfg, status=status)

        to_connect = [
            rt for rt in self._runtimes.values() if rt.config.enabled and not rt.config.lazy
        ]
        if to_connect:
            await asyncio.gather(
                *(self._connect_runtime(rt) for rt in to_connect),
                return_exceptions=True,
            )

    async def stop(self) -> None:
        """Cleanly close all connected MCP clients/subprocesses in their owner tasks."""
        runtimes = list(self._runtimes.values())

        async def _close_one(rt: _ServerRuntime) -> None:
            owner_task = rt.session_task
            stop_ev = rt.stop_event
            rt.session_task = None
            rt.stop_event = None
            rt.client = None
            rt.status.connected = False
            rt.status.tool_count = 0
            if stop_ev is not None:
                stop_ev.set()
            if owner_task is not None and not owner_task.done():
                try:
                    await asyncio.wait_for(owner_task, timeout=_DEFAULT_STOP_TIMEOUT_S)
                except TimeoutError:
                    owner_task.cancel()
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(owner_task, timeout=1.0)
                except BaseException as exc:
                    logger.debug(
                        "MCP server '%s' shutdown error: %s",
                        rt.config.name,
                        exc,
                    )

        if runtimes:
            await asyncio.gather(*(_close_one(rt) for rt in runtimes), return_exceptions=True)

        self._tools.clear()
        self._tools_tuple = ()
        self._tool_defs_cache.clear()
        self._started = False

    def list_servers(self) -> list[dict[str, Any]]:
        """Return sanitized runtime status dicts for all configured MCP servers."""
        return [rt.status.to_dict() for rt in self._runtimes.values()]

    def list_tools(self) -> list[McpToolInfo]:
        """Return all cached MCP tool descriptors."""
        return list(self._tools.values())

    def get_tool(self, qualified_name: str) -> McpToolInfo | None:
        return self._tools.get(qualified_name)

    def is_mcp_tool(self, qualified_name: str) -> bool:
        if qualified_name in self._tools:
            return True
        if "__" in qualified_name:
            server_name = qualified_name.split("__", 1)[0]
            return server_name in self._runtimes
        return False

    def get_tool_definition(self, qualified_name: str) -> ToolDefinition | None:
        """Return a cached ToolDefinition for *qualified_name* (stable schema identity)."""
        cached = self._tool_defs_cache.get(qualified_name)
        if cached is not None:
            return cached
        info = self._tools.get(qualified_name)
        if info is None:
            return None
        td = info.to_tool_definition()
        self._tool_defs_cache[qualified_name] = td
        return td

    def select_tools_for_goal(
        self,
        goal: str,
        *,
        max_tools: int = DEFAULT_MAX_MCP_TOOLS,
    ) -> list[McpToolInfo]:
        """Dynamically select up to ``max_tools`` cached MCP tools relevant to ``goal``."""
        return select_tools_for_goal(goal, self._tools_tuple, max_tools=max_tools)

    async def call_tool(
        self,
        qualified_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Invoke a namespaced MCP tool (``server__tool``) with timeout and sanitized audit."""
        t0 = time.monotonic()
        if "__" not in qualified_name:
            err = f"Invalid MCP tool name {qualified_name!r}; expected '<server>__<tool>'."
            self._audit_mcp_call(
                server="unknown", tool=qualified_name, duration_ms=0, ok=False, error=err
            )
            return {
                "ok": False,
                "error": err,
                "goal_verified": False,
                "verification_scope": "mcp",
            }

        server_name, tool_name = qualified_name.split("__", 1)
        runtime = self._runtimes.get(server_name)
        if runtime is None:
            err = f"Unknown MCP server '{server_name}'."
            self._audit_mcp_call(
                server=server_name, tool=tool_name, duration_ms=0, ok=False, error=err
            )
            return {
                "ok": False,
                "server": server_name,
                "tool": tool_name,
                "error": err,
                "goal_verified": False,
                "verification_scope": "mcp",
            }

        if not runtime.config.enabled:
            err = f"MCP server '{server_name}' is disabled."
            self._audit_mcp_call(
                server=server_name, tool=tool_name, duration_ms=0, ok=False, error=err
            )
            return {
                "ok": False,
                "server": server_name,
                "tool": tool_name,
                "error": err,
                "goal_verified": False,
                "verification_scope": "mcp",
            }

        if not runtime.status.connected or runtime.client is None:
            connected = await self._connect_runtime(runtime)
            if not connected or runtime.client is None:
                duration_ms = int((time.monotonic() - t0) * 1000)
                err = runtime.status.error or f"MCP server '{server_name}' is unavailable."
                self._audit_mcp_call(
                    server=server_name,
                    tool=tool_name,
                    duration_ms=duration_ms,
                    ok=False,
                    error=err,
                )
                return {
                    "ok": False,
                    "server": server_name,
                    "tool": tool_name,
                    "error": err,
                    "duration_ms": duration_ms,
                    "goal_verified": False,
                    "verification_scope": "mcp",
                }

        eff_timeout = (
            float(timeout)
            if timeout is not None and timeout > 0
            else (runtime.config.call_timeout_seconds or self._default_call_timeout)
        )
        call_args = dict(arguments) if isinstance(arguments, dict) else {}

        try:
            call_coro = runtime.client.call_tool(
                tool_name,
                call_args,
                read_timeout_seconds=eff_timeout,
            )
        except TypeError:
            # Support minimal test doubles whose call_tool signature omits read_timeout_seconds
            call_coro = runtime.client.call_tool(tool_name, call_args)

        try:
            raw_result = await asyncio.wait_for(call_coro, timeout=eff_timeout)
        except TimeoutError:
            duration_ms = int((time.monotonic() - t0) * 1000)
            err = f"MCP tool '{qualified_name}' timed out after {eff_timeout:.1f}s."
            self._audit_mcp_call(
                server=server_name,
                tool=tool_name,
                duration_ms=duration_ms,
                ok=False,
                error="mcp_tool_timeout",
            )
            return {
                "ok": False,
                "server": server_name,
                "tool": tool_name,
                "qualified_name": qualified_name,
                "error": "mcp_tool_timeout",
                "message": err,
                "duration_ms": duration_ms,
                "goal_verified": False,
                "verification_scope": "mcp",
            }
        except Exception as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            err = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self._audit_mcp_call(
                server=server_name,
                tool=tool_name,
                duration_ms=duration_ms,
                ok=False,
                error=err,
            )
            return {
                "ok": False,
                "server": server_name,
                "tool": tool_name,
                "qualified_name": qualified_name,
                "error": err,
                "duration_ms": duration_ms,
                "goal_verified": False,
                "verification_scope": "mcp",
            }

        duration_ms = int((time.monotonic() - t0) * 1000)
        if isinstance(raw_result, dict):
            is_error = bool(raw_result.get("is_error") or raw_result.get("isError"))
            structured = raw_result.get("structured_content") or raw_result.get("structuredContent")
            content_text = _extract_content_text(raw_result.get("content"))
        else:
            is_error = bool(
                getattr(raw_result, "is_error", False) or getattr(raw_result, "isError", False)
            )
            structured = getattr(raw_result, "structured_content", None)
            if structured is None:
                structured = getattr(raw_result, "structuredContent", None)
            content_text = _extract_content_text(getattr(raw_result, "content", None))

        ok = not is_error
        err_out = content_text or "mcp_tool_error" if is_error else None
        self._audit_mcp_call(
            server=server_name,
            tool=tool_name,
            duration_ms=duration_ms,
            ok=ok,
            error=err_out,
        )
        out: dict[str, Any] = {
            "ok": ok,
            "server": server_name,
            "tool": tool_name,
            "qualified_name": qualified_name,
            "is_error": is_error,
            "content": content_text,
            "duration_ms": duration_ms,
            "goal_verified": ok,
            "verification_scope": "mcp",
        }
        if structured is not None:
            out["structured_content"] = structured
        if err_out is not None:
            out["error"] = err_out
        return out
