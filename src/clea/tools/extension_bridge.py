"""Authenticated localhost WebSocket bridge for Clea's zero-banner MV3 browser extension.

Listens strictly on ``127.0.0.1`` (never ``0.0.0.0``) using ``websockets`` and validates
a per-install 256-bit token in constant time (``hmac.compare_digest``) on every incoming
extension WebSocket handshake. Exposes ``b1..bN`` DOM snapshot/act, tab/PWA listing and
navigation, and background-capable page reading matching ``cdp_bridge.py`` primitives.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from clea.core import auth
from clea.paths import default_data_dir

logger = logging.getLogger(__name__)

DEFAULT_EXT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_EXT_BRIDGE_PORT = 8766
EXT_BRIDGE_PORT_ENV = "CLEA_EXT_BRIDGE_PORT"
EXT_BRIDGE_TOKEN_FILENAME = "extension_bridge.token"
EXT_PROTOCOL_NAME = "clea-ext.v1"
EXT_TOKEN_SUBPROTOCOL_PREFIX = "clea-ext.token."

DEFAULT_EXT_COMMAND_TIMEOUT_S = 5.0
DEFAULT_EXT_NAV_SETTLE_TIMEOUT_S = 2.5
DEFAULT_EXT_ACT_SETTLE_TIMEOUT_S = 1.5
DEFAULT_MAX_SNAPSHOT_ELEMENTS = 60
DEFAULT_MAX_SNAPSHOT_CHARS = 6000
MAX_LABEL_CHARS = 140
MAX_VALUE_CHARS = 120

_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1"})
_LOOPBACK_PEER_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_CHROMIUM_EXT_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}$")
_DISABLED_PORT_VALUES = frozenset({"off", "disabled", "none", "false", "no"})

_STRIPPED_HOST_SUBDOMAINS: tuple[str, ...] = (
    "www.",
    "m.",
    "mobile.",
    "open.",
    "web.",
    "app.",
    "music.",
    "play.",
)

_BROWSER_TITLE_SUFFIXES: tuple[str, ...] = (
    " - google chrome",
    " - microsoft edge",
    " - brave",
    " - chromium",
)

VALID_EXTENSION_ACT_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "type",
        "set_value",
        "clear",
        "press",
        "select",
        "scroll",
        "focus",
    }
)


class ExtensionBridgeError(RuntimeError):
    """Base error for MV3 extension bridge failures."""


class ExtensionUnavailableError(ExtensionBridgeError):
    """Raised when the MV3 browser extension is not connected or disconnected mid-call."""


class ExtensionRestrictedPageError(ExtensionBridgeError):
    """Raised when Chrome/Edge blocks scripting on a restricted page (e.g. chrome://)."""

    def __init__(self, message: str, *, url: str = "") -> None:
        self.url = url
        super().__init__(message)


class ExtensionCommandError(ExtensionBridgeError):
    """Raised when the MV3 extension returns a structured JSON-RPC error."""

    def __init__(
        self,
        method: str,
        code: str,
        message: str,
        *,
        data: Any = None,
    ) -> None:
        self.method = method
        self.code = code
        self.raw_message = message
        self.data = data
        super().__init__(f"Extension {method} error ({code}): {message}")


@dataclass(frozen=True)
class ExtensionTabInfo:
    """Normalized open tab or installed PWA window reported by the MV3 extension."""

    id: int
    window_id: int | None
    window_type: str  # "app" | "popup" | "normal"
    title: str
    url: str
    active: bool = False
    focused: bool = False
    audible: bool = False
    window_state: str | None = None
    index: int = 0
    incognito: bool = False

    @property
    def is_pwa(self) -> bool:
        return self.window_type == "app"

    @property
    def target_id(self) -> str:
        return str(self.id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target_id": self.target_id,
            "window_id": self.window_id,
            "window_type": self.window_type,
            "window_state": self.window_state,
            "title": self.title,
            "url": self.url,
            "active": self.active,
            "focused": self.focused,
            "audible": self.audible,
            "is_pwa": self.is_pwa,
        }


@dataclass(frozen=True)
class CachedExtensionRef:
    """Cached ``b1..bN`` DOM element reference issued by ``dom.snapshot``."""

    ref: str
    tab_id: int
    role: str
    tag: str
    name: str
    value: str | None
    url: str
    title: str
    is_pwa: bool = False
    disabled: bool = False
    focused: bool = False
    href: str | None = None


def _validate_loopback_host(host: str) -> str:
    clean = (host or "").strip()
    if clean not in _LOOPBACK_BIND_HOSTS:
        raise ValueError(
            f"Refusing to bind Clea extension bridge to non-loopback address {host!r}. "
            "Use '127.0.0.1' only."
        )
    return clean


def default_extension_token_path(data_dir: Path | None = None) -> Path:
    """Return the default per-install token file path (does not create directories)."""
    return (data_dir or default_data_dir()) / EXT_BRIDGE_TOKEN_FILENAME


def generate_extension_token() -> str:
    """Generate a cryptographically random 256-bit URL-safe token."""
    return secrets.token_urlsafe(32)


def load_or_create_extension_token(path: Path) -> str:
    """Load the persisted per-install bridge token, or create & lock down a new one."""
    existing = auth.read_token(path)
    if existing and len(existing) >= 16 and not any(ch.isspace() for ch in existing):
        return existing
    token = generate_extension_token()
    auth.write_token(token, path)
    return token


def extension_bridge_port_from_env(
    env: Mapping[str, str] | None = None,
    *,
    default: int = DEFAULT_EXT_BRIDGE_PORT,
) -> int | None:
    """Parse ``CLEA_EXT_BRIDGE_PORT`` returning an int port, ``None`` if disabled, or *default*."""
    env_map = os.environ if env is None else env
    raw = env_map.get(EXT_BRIDGE_PORT_ENV)
    if raw is None or not raw.strip():
        return default
    cleaned = raw.strip().lower()
    if cleaned in _DISABLED_PORT_VALUES:
        return None
    try:
        port = int(cleaned)
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to %d.", EXT_BRIDGE_PORT_ENV, raw, default)
        return default
    if 0 <= port <= 65535:
        return port
    logger.warning("Out-of-range %s=%d; falling back to %d.", EXT_BRIDGE_PORT_ENV, port, default)
    return default


def extension_client_subprotocols(token: str) -> list[str]:
    """Return the ``Sec-WebSocket-Protocol`` list offered by the MV3 extension."""
    return [EXT_PROTOCOL_NAME, f"{EXT_TOKEN_SUBPROTOCOL_PREFIX}{token}"]


def extract_extension_token_from_headers(headers: Headers) -> str | None:
    """Extract auth token from ``Authorization: Bearer`` or ``Sec-WebSocket-Protocol``."""
    auth_values = headers.get_all("Authorization")
    for raw_auth in auth_values:
        stripped = raw_auth.strip()
        if len(stripped) > 7 and stripped[:7].lower() == "bearer ":
            candidate = stripped[7:].strip()
            if candidate:
                return candidate

    proto_header = ", ".join(headers.get_all("Sec-WebSocket-Protocol"))
    if proto_header:
        for part in proto_header.split(","):
            candidate = part.strip()
            if candidate.startswith(EXT_TOKEN_SUBPROTOCOL_PREFIX):
                tok = candidate[len(EXT_TOKEN_SUBPROTOCOL_PREFIX) :]
                if tok:
                    return tok
    return None


def is_valid_extension_origin(
    origin: str,
    *,
    allowed_origins: frozenset[str] | None = None,
) -> bool:
    """Validate an Origin header against an explicit allowlist or Chromium extension origin rule."""
    clean = origin.strip().rstrip("/").lower()
    if not clean or "*" in clean or clean == "null":
        return False
    if allowed_origins is not None:
        return clean in allowed_origins
    return bool(_CHROMIUM_EXT_ORIGIN_RE.fullmatch(clean))


def _normalize_ref(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("Browser element ref must be a non-empty string (e.g. 'b1').")
    cleaned = ref.strip().lstrip("@").lower()
    if not re.fullmatch(r"b[0-9]+", cleaned):
        raise ValueError(f"Invalid browser element ref: {ref!r}. Expected format like 'b1'.")
    return cleaned


def _truncate_text(text: str, limit: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


_TWO_PART_PUBLIC_SUFFIX_SLDS = frozenset({"co", "com", "org", "net", "gov", "edu", "ac"})


def _normalize_host(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    s = raw.strip().lower()
    if not s:
        return ""
    if "://" in s or "/" in s or "." in s or ":" in s:
        candidate = s if "://" in s else f"https://{s}"
        with contextlib.suppress(Exception):
            parsed = urllib.parse.urlsplit(candidate)
            host = (parsed.hostname or "").lower().strip(".")
            if host:
                for prefix in _STRIPPED_HOST_SUBDOMAINS:
                    if host.startswith(prefix) and len(host) > len(prefix):
                        remainder = host[len(prefix) :]
                        rem_parts = [p for p in remainder.split(".") if p]
                        is_two_part_psl = (
                            len(rem_parts) == 2 and rem_parts[0] in _TWO_PART_PUBLIC_SUFFIX_SLDS
                        )
                        if len(rem_parts) >= 2 and not is_two_part_psl:
                            host = remainder
                        break
                return host
    return s


def _is_domain_or_url_hint(raw: str | None, normalized_host: str) -> bool:
    if not raw or not isinstance(raw, str):
        return False
    s = raw.strip().lower()
    if not s:
        return False
    if "://" in s or "/" in s or ":" in s:
        return True
    if normalized_host == "localhost":
        return True
    return "." in normalized_host


def _schemes_compatible(url_a: str | None, url_b: str | None) -> bool:
    sa = urllib.parse.urlsplit(url_a).scheme.lower() if url_a and "://" in url_a else ""
    sb = urllib.parse.urlsplit(url_b).scheme.lower() if url_b and "://" in url_b else ""
    if not sa or not sb or sa == sb:
        return True
    return sa in {"http", "https"} and sb in {"http", "https"}


def _extract_explicit_port(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if "://" in s:
        with contextlib.suppress(Exception):
            parsed = urllib.parse.urlsplit(s)
            scheme = parsed.scheme.lower()
            port = parsed.port
            if port is None:
                return ""
            if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
                return ""
            return str(port)
        return None
    host_port = re.split(r"[/?#]", s, maxsplit=1)[0]
    m = re.search(r":(\d+)$", host_port)
    if m:
        port_str = m.group(1)
        return "" if port_str in {"80", "443"} else port_str
    return None


def _ports_compatible(url_a: str | None, url_b: str | None) -> bool:
    pa = _extract_explicit_port(url_a)
    pb = _extract_explicit_port(url_b)
    if pa is None or pb is None:
        return True
    return pa == pb


def _extract_origin(url: str | None) -> str:
    if not url or "://" not in url:
        return ""
    with contextlib.suppress(Exception):
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        if scheme and hostname:
            host_fmt = f"[{hostname}]" if ":" in hostname else hostname
            port = parsed.port
            if (
                port is None
                or (scheme == "http" and port == 80)
                or (scheme == "https" and port == 443)
            ):
                return f"{scheme}://{host_fmt}"
            return f"{scheme}://{host_fmt}:{port}"
        if scheme and parsed.netloc:
            return f"{scheme}://{parsed.netloc.lower()}"
    return ""


def _host_brand_token(host: str) -> str:
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 2:
        if parts[-2] in {"co", "com", "org", "net", "gov", "edu", "ac"} and len(parts) >= 3:
            return parts[-3]
        return parts[-2]
    return parts[0]


def _strip_browser_title_suffix(title: str) -> str:
    low = " ".join((title or "").strip().lower().split())
    for suffix in _BROWSER_TITLE_SUFFIXES:
        if low.endswith(suffix) and len(low) > len(suffix):
            return low[: -len(suffix)].strip()
    return low


def _is_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    low = url.strip().lower()
    return low.startswith(("http://", "https://"))


def _parse_optional_tab_id(target_id: str | int | None) -> int | None:
    if target_id is None or isinstance(target_id, bool):
        return None
    if isinstance(target_id, int):
        return target_id
    s = str(target_id).strip()
    if s.isdigit():
        return int(s)
    return None


def _ws_is_open(ws: ServerConnection | None) -> bool:
    if ws is None:
        return False
    state = getattr(ws, "state", None)
    if state is not None:
        state_name = getattr(state, "name", None)
        if isinstance(state_name, str):
            return state_name.upper() == "OPEN"
    close_code = getattr(ws, "close_code", None)
    if close_code is not None:
        return False
    return True


def _is_unverified_nav_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low:
        return True
    return (
        low == "about:blank"
        or low.startswith(("about:blank#", "about:blank?"))
        or low.startswith(("chrome://newtab", "edge://newtab", "chrome-error://", "edge-error://"))
    )


def _remote_peer_is_loopback(connection: ServerConnection) -> bool:
    remote = getattr(connection, "remote_address", None)
    if remote is None:
        return False
    if isinstance(remote, tuple) and remote:
        raw_ip = str(remote[0]).strip().lower()
    elif isinstance(remote, str) and remote.strip():
        raw_ip = remote.strip().lower()
    else:
        return False
    if raw_ip in _LOOPBACK_PEER_IPS:
        return True
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        if addr.is_loopback:
            return True
        mapped = getattr(addr, "ipv4_mapped", None)
        return bool(mapped is not None and mapped.is_loopback)
    except ValueError:
        return False


class ExtensionBridge:
    """Localhost authenticated WebSocket bridge server + ``b1..bN`` DOM RPC client."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_EXT_BRIDGE_HOST,
        port: int = DEFAULT_EXT_BRIDGE_PORT,
        token: str | None = None,
        token_file: Path | str | None = None,
        allowed_origins: Iterable[str] | None = None,
        require_origin: bool = False,
        command_timeout: float = DEFAULT_EXT_COMMAND_TIMEOUT_S,
        on_audit: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.host = _validate_loopback_host(host)
        if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
            raise ValueError(f"port must be an integer in 0..65535, got {port!r}.")
        self.port = port
        self._explicit_token = token
        self._token: str = token or ""
        self._token_file = Path(token_file) if token_file is not None else None
        self._allowed_origins: frozenset[str] | None = (
            auth.normalize_origins(allowed_origins) if allowed_origins is not None else None
        )
        self._require_origin = bool(require_origin)
        self._command_timeout = max(0.1, float(command_timeout))
        self._on_audit = on_audit

        self._server: Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._state_lock = threading.RLock()
        self._active_ws: ServerConnection | None = None
        self._browser_name: str | None = None
        self._extension_version: str | None = None
        self._connected_at: float | None = None
        self._last_heartbeat_at: float | None = None

        self._next_req_seq = 0
        # Map req_id -> (ws, future) on self._loop
        self._pending: dict[str, tuple[ServerConnection, asyncio.Future[dict[str, Any]]]] = {}

        # b1..bN DOM ref cache
        self._cache_lock = threading.RLock()
        self._refs_by_tab: dict[int, dict[str, CachedExtensionRef]] = {}
        self._latest_refs: dict[str, CachedExtensionRef] = {}
        self._last_tab_id: int | None = None
        self._last_snapshot_monotonic: float = 0.0

    @property
    def token(self) -> str:
        """Return the active bridge token (populated on start or from constructor)."""
        return self._token

    @property
    def token_file(self) -> Path | None:
        return self._token_file

    @property
    def bound_port(self) -> int:
        """Return the actual bound localhost TCP port."""
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._loop is not None and not self._loop.is_closed()

    @property
    def is_connected(self) -> bool:
        """Return True when an authenticated MV3 extension session is actively open."""
        if not self.is_running:
            return False
        with self._state_lock:
            return _ws_is_open(self._active_ws)

    @property
    def browser_name(self) -> str | None:
        with self._state_lock:
            return self._browser_name

    @property
    def extension_version(self) -> str | None:
        with self._state_lock:
            return self._extension_version

    @property
    def last_snapshot_monotonic(self) -> float:
        with self._cache_lock:
            return self._last_snapshot_monotonic

    def _emit_audit(self, action: str, **details: Any) -> None:
        if self._on_audit is None:
            return
        with contextlib.suppress(Exception):
            self._on_audit(action, details)

    async def start(self) -> None:
        """Ensure per-install token exists and start listening strictly on loopback."""
        if self._server is not None:
            return
        if self._explicit_token:
            self._token = self._explicit_token
            if self._token_file is not None and not self._token_file.exists():
                auth.write_token(self._token, self._token_file)
        else:
            path = self._token_file or default_extension_token_path()
            self._token_file = path
            self._token = await asyncio.to_thread(load_or_create_extension_token, path)

        self._loop = asyncio.get_running_loop()
        try:
            self._server = await serve(
                self._handle_connection,
                self.host,
                self.port,
                process_request=self._authenticate,
                select_subprotocol=self._select_subprotocol,
                max_size=16 * 1024 * 1024,
            )
        except Exception:
            self._loop = None
            raise
        logger.info(
            "Clea MV3 extension bridge listening on ws://%s:%d",
            self.host,
            self.bound_port,
        )

    async def stop(self) -> None:
        """Disconnect any active extension, fail pending calls, and shut down the server."""
        with self._state_lock:
            active_ws = self._active_ws
            self._active_ws = None
            self._browser_name = None
            self._extension_version = None
            self._connected_at = None

        self._fail_pending_for_ws(None, "Extension bridge shutting down.")
        self._clear_ref_cache()

        if active_ws is not None:
            with contextlib.suppress(Exception):
                await active_ws.close(1001, "bridge stopping")

        server = self._server
        self._server = None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
        self._loop = None

    async def __aenter__(self) -> ExtensionBridge:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    # ------------------------------------------------------------------ Handshake security

    @staticmethod
    def _select_subprotocol(_connection: ServerConnection, offered: Iterable[str]) -> str | None:
        return EXT_PROTOCOL_NAME if EXT_PROTOCOL_NAME in offered else None

    def _authenticate(self, connection: ServerConnection, request: Request) -> Response | None:
        """Validate loopback peer, local Host, extension Origin, and constant-time token."""
        if not _remote_peer_is_loopback(connection):
            logger.warning("Rejected extension bridge connection from non-loopback peer.")
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")

        headers: Headers = request.headers
        hosts = headers.get_all("Host")
        if len(hosts) != 1 or not auth.host_header_is_local(hosts[0]):
            logger.warning("Rejected extension bridge connection: invalid/non-local Host header.")
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")

        origins = headers.get_all("Origin")
        if len(origins) > 1:
            logger.warning("Rejected extension bridge connection: multiple Origin headers.")
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")
        if origins:
            if not is_valid_extension_origin(origins[0], allowed_origins=self._allowed_origins):
                logger.warning(
                    "Rejected extension bridge connection: disallowed Origin %r.",
                    origins[0],
                )
                return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")
        elif self._require_origin or self._allowed_origins is not None:
            logger.warning("Rejected extension bridge connection: missing required Origin header.")
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")

        supplied = extract_extension_token_from_headers(headers)
        if not supplied or not self._token:
            logger.warning("Rejected extension bridge connection: missing auth token.")
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        if not hmac.compare_digest(self._token.encode("utf-8"), supplied.encode("utf-8")):
            logger.warning("Rejected extension bridge connection: invalid auth token.")
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")

        return None

    # ------------------------------------------------------------------ Connection loop

    def _fail_pending_for_ws(self, ws: ServerConnection | None, reason: str) -> None:
        to_fail: list[asyncio.Future[dict[str, Any]]] = []
        for req_id in list(self._pending.keys()):
            owner_ws, fut = self._pending[req_id]
            if ws is None or owner_ws is ws:
                self._pending.pop(req_id, None)
                to_fail.append(fut)
        for fut in to_fail:
            if not fut.done():
                fut.set_exception(ExtensionUnavailableError(reason))

    def _clear_ref_cache(self) -> None:
        with self._cache_lock:
            self._refs_by_tab.clear()
            self._latest_refs.clear()
            self._last_tab_id = None
            self._last_snapshot_monotonic = 0.0

    @staticmethod
    async def _close_superseded(ws: ServerConnection) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(1000, "superseded"), timeout=1.0)

    async def _handle_connection(self, ws: ServerConnection) -> None:
        """Track a single active authenticated extension WebSocket and route RPC frames."""
        previous_ws: ServerConnection | None = None
        with self._state_lock:
            if self._active_ws is not None and self._active_ws is not ws:
                previous_ws = self._active_ws
            self._active_ws = ws
            self._browser_name = None
            self._extension_version = None
            self._connected_at = time.monotonic()
            self._last_heartbeat_at = self._connected_at

        if previous_ws is not None:
            self._fail_pending_for_ws(previous_ws, "Replaced by a newer extension connection.")
            self._clear_ref_cache()
            # Close superseded socket asynchronously so a half-open previous peer never
            # stalls the new connection's receive loop.
            asyncio.create_task(self._close_superseded(previous_ws))

        self._emit_audit(
            "extension_bridge_connected",
            transport="mv3_extension",
            port=self.bound_port,
        )
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    frame = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(frame, dict):
                    continue
                await self._dispatch_incoming(ws, frame)
        except ConnectionClosed:
            pass
        except Exception as exc:
            logger.debug("Extension bridge connection loop error: %s", exc)
        finally:
            self._fail_pending_for_ws(ws, "MV3 browser extension disconnected.")
            was_active = False
            with self._state_lock:
                if self._active_ws is ws:
                    self._active_ws = None
                    self._browser_name = None
                    self._extension_version = None
                    self._connected_at = None
                    was_active = True
            if was_active:
                self._clear_ref_cache()
                self._emit_audit(
                    "extension_bridge_disconnected",
                    transport="mv3_extension",
                    port=self.bound_port,
                )

    async def _dispatch_incoming(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        # Handle extension-initiated notifications / pings
        method = frame.get("method")
        if isinstance(method, str):
            params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
            if method == "bridge.hello":
                raw_browser = str(params.get("browser") or "").strip().lower()
                raw_ver = str(params.get("version") or "").strip()
                with self._state_lock:
                    if self._active_ws is ws:
                        self._browser_name = raw_browser or None
                        self._extension_version = raw_ver or None
                        self._last_heartbeat_at = time.monotonic()
                if "id" in frame and frame["id"] is not None:
                    ack = json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": {"ok": True}})
                    with contextlib.suppress(Exception):
                        await ws.send(ack)
                return
            if method == "bridge.ping":
                with self._state_lock:
                    if self._active_ws is ws:
                        self._last_heartbeat_at = time.monotonic()
                if "id" in frame and frame["id"] is not None:
                    with contextlib.suppress(Exception):
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": frame["id"],
                                    "result": {"pong": True, "ts": int(time.time() * 1000)},
                                }
                            )
                        )
                return
            return

        # Handle RPC response to a pending server-to-extension request
        req_id = frame.get("id")
        if req_id is None:
            return
        entry = self._pending.pop(str(req_id), None)
        if entry is None:
            return
        _, fut = entry
        if fut.done():
            return

        err = frame.get("error")
        if err is not None:
            if isinstance(err, dict):
                code = str(err.get("code") or "extension_error")
                msg = str(err.get("message") or err)
                data = err.get("data")
            else:
                code = "extension_error"
                msg = str(err)
                data = None
            if code == "restricted_page":
                url = str(data.get("url") or "") if isinstance(data, dict) else ""
                fut.set_exception(ExtensionRestrictedPageError(msg, url=url))
            else:
                fut.set_exception(ExtensionCommandError("rpc", code, msg, data=data))
            return

        result = frame.get("result")
        fut.set_result(result if isinstance(result, dict) else {"value": result})

    # ------------------------------------------------------------------ JSON-RPC client

    async def _call_on_server_loop(
        self,
        method: str,
        params: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        with self._state_lock:
            ws = self._active_ws
        if not _ws_is_open(ws):
            raise ExtensionUnavailableError("MV3 browser extension is not connected.")
        assert ws is not None

        loop = asyncio.get_running_loop()
        self._next_req_seq += 1
        req_id = f"ext_{self._next_req_seq}"
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = (ws, fut)

        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params:
            payload["params"] = params

        try:
            await asyncio.wait_for(ws.send(json.dumps(payload)), timeout=timeout)
        except TimeoutError:
            self._pending.pop(req_id, None)
            raise
        except Exception as exc:
            self._pending.pop(req_id, None)
            raise ExtensionUnavailableError(f"Failed sending {method} to extension: {exc}") from exc

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(
                f"Extension command {method} timed out after {timeout:.1f}s"
            ) from exc
        except ExtensionCommandError as exc:
            raise ExtensionCommandError(method, exc.code, exc.raw_message, data=exc.data) from exc
        finally:
            self._pending.pop(req_id, None)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Invoke a JSON-RPC method on the connected MV3 extension (cross-loop safe)."""
        eff_timeout = self._command_timeout if timeout is None else max(0.05, float(timeout))
        server_loop = self._loop
        if server_loop is None or server_loop.is_closed() or not self.is_running:
            raise ExtensionUnavailableError("MV3 extension bridge is not running.")

        current_loop = asyncio.get_running_loop()
        if current_loop is server_loop:
            return await self._call_on_server_loop(method, params, eff_timeout)

        # Bridge cleanly across event loops (e.g. CDPBridge background sync loop -> daemon loop)
        try:
            cfut = asyncio.run_coroutine_threadsafe(
                self._call_on_server_loop(method, params, eff_timeout),
                server_loop,
            )
        except RuntimeError as exc:
            raise ExtensionUnavailableError(
                f"MV3 extension bridge loop unavailable: {exc}"
            ) from exc
        return await asyncio.wrap_future(cfut)

    # ------------------------------------------------------------------ Tab & PWA matching

    @staticmethod
    def _parse_tab_item(item: Mapping[str, Any]) -> ExtensionTabInfo | None:
        raw_id = item.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            return None
        raw_wid = item.get("windowId", item.get("window_id"))
        win_id = (
            int(raw_wid) if isinstance(raw_wid, int) and not isinstance(raw_wid, bool) else None
        )
        raw_wtype = str(item.get("windowType") or item.get("window_type") or "normal").lower()
        if raw_wtype not in {"app", "popup", "normal"}:
            raw_wtype = "app" if item.get("isPwa") or item.get("is_pwa") else "normal"
        raw_wstate = item.get("windowState", item.get("window_state"))
        wstate = str(raw_wstate) if isinstance(raw_wstate, str) and raw_wstate else None
        return ExtensionTabInfo(
            id=raw_id,
            window_id=win_id,
            window_type=raw_wtype,
            window_state=wstate,
            title=str(item.get("title") or ""),
            url=str(item.get("url") or ""),
            active=bool(item.get("active", False)),
            focused=bool(item.get("focused", False)),
            audible=bool(item.get("audible", False)),
            index=int(item.get("index", 0)) if isinstance(item.get("index"), int) else 0,
            incognito=bool(item.get("incognito", False)),
        )

    async def list_tabs(self) -> list[ExtensionTabInfo]:
        """Return open browser tabs and installed PWA app windows."""
        res = await self.call("tabs.list")
        raw_tabs = res.get("tabs") or []
        tabs: list[ExtensionTabInfo] = []
        for item in raw_tabs:
            if not isinstance(item, Mapping):
                continue
            parsed = self._parse_tab_item(item)
            if parsed is not None:
                tabs.append(parsed)
        return tabs

    def select_tab(
        self,
        tabs: Sequence[ExtensionTabInfo],
        origin_or_host: str | None = None,
        *,
        prefer_pwa: bool | None = False,
        title_hint: str | None = None,
        preferred_tab_id: int | None = None,
    ) -> ExtensionTabInfo | None:
        """Select the best matching tab strictly respecting PWA vs regular-tab boundaries."""
        if not tabs:
            return None

        if prefer_pwa is True:
            pool = [t for t in tabs if t.is_pwa]
        elif prefer_pwa is False:
            pool = [t for t in tabs if not t.is_pwa]
        else:
            pool = list(tabs)

        if not pool:
            return None

        target_url_clean = (origin_or_host or "").strip().lower()
        target_origin = _extract_origin(origin_or_host)
        target_host = _normalize_host(origin_or_host)
        allow_brand_fallback = bool(target_host) and not _is_domain_or_url_hint(
            origin_or_host, target_host
        )
        target_brand = _host_brand_token(target_host) if allow_brand_fallback else ""
        hint_raw_low = " ".join((title_hint or "").strip().lower().split())
        hint_clean = _strip_browser_title_suffix(hint_raw_low)

        def _score(t: ExtensionTabInfo) -> tuple[int, int, int, int, int, int]:
            t_url_clean = (t.url or "").strip().lower()
            t_origin = _extract_origin(t.url)
            t_host = _normalize_host(t.url)
            t_brand = _host_brand_token(t_host) if (allow_brand_fallback and t_host) else ""
            t_title_low = " ".join((t.title or "").strip().lower().split())
            t_title_clean = _strip_browser_title_suffix(t_title_low)

            match_rank = 0
            target_url_trimmed = target_url_clean.rstrip("/")
            t_url_trimmed = t_url_clean.rstrip("/")
            if (
                ("://" in target_url_clean or target_url_clean.startswith("about:"))
                and t_url_clean
                and (
                    t_url_clean == target_url_clean
                    or (target_url_trimmed and t_url_trimmed == target_url_trimmed)
                )
            ):
                match_rank = 6
            elif target_origin and t_origin and t_origin == target_origin:
                match_rank = 5
            elif (
                target_host
                and t_host
                and _schemes_compatible(origin_or_host, t.url)
                and _ports_compatible(origin_or_host, t.url)
                and (
                    t_host == target_host
                    or ("." in target_host and "." in t_host and t_host.endswith(f".{target_host}"))
                )
            ):
                match_rank = 4
            elif allow_brand_fallback and target_brand and t_brand and target_brand == t_brand:
                match_rank = 3
            elif allow_brand_fallback and target_brand and target_brand in t_title_low:
                match_rank = 2

            title_rank = 0
            title_specificity = 0
            if hint_clean:
                if hint_clean == t_title_clean or (hint_raw_low and hint_raw_low == t_title_low):
                    title_rank = 3
                    title_specificity = len(t_title_clean)
                elif (
                    hint_clean in t_title_clean
                    or (t_title_clean and t_title_clean in hint_clean)
                    or (t_title_low and hint_raw_low and t_title_low in hint_raw_low)
                ):
                    title_rank = 2
                    title_specificity = len(t_title_clean)

            apply_preferred = match_rank == 0 and title_rank == 0
            is_preferred = (
                1
                if (apply_preferred and preferred_tab_id is not None and t.id == preferred_tab_id)
                else 0
            )
            non_blank = 0 if t.url.startswith(("about:blank", "chrome://newtab")) else 1
            if t.focused and non_blank:
                focus_rank = 4
            elif t.active and is_preferred and non_blank:
                focus_rank = 3
            elif t.active or t.focused:
                focus_rank = 2
            elif is_preferred:
                focus_rank = 1
            else:
                focus_rank = 0
            return (match_rank, title_rank, title_specificity, focus_rank, is_preferred, non_blank)

        best = max(pool, key=_score)
        if prefer_pwa is True and (origin_or_host or title_hint):
            best_score = _score(best)
            if best_score[0] == 0 and best_score[1] == 0:
                return None
        return best

    async def find_tab(
        self,
        origin_or_host: str | None = None,
        *,
        prefer_pwa: bool = False,
        title_hint: str | None = None,
    ) -> ExtensionTabInfo | None:
        tabs = await self.list_tabs()
        with self._cache_lock:
            pref_id = self._last_tab_id
        return self.select_tab(
            tabs,
            origin_or_host,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
            preferred_tab_id=pref_id,
        )

    async def _resolve_tab(
        self,
        *,
        target_id: str | int | None = None,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
        origin_or_host: str | None = None,
    ) -> ExtensionTabInfo | None:
        if target_id is not None:
            tab_id_int = _parse_optional_tab_id(target_id)
            if tab_id_int is None:
                return None
            tabs = await self.list_tabs()
            for t in tabs:
                if t.id == tab_id_int:
                    return t
            return None
        tabs = await self.list_tabs()
        with self._cache_lock:
            pref_id = self._last_tab_id
        return self.select_tab(
            tabs,
            origin_or_host,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
            preferred_tab_id=pref_id,
        )

    # ------------------------------------------------------------------ High-level operations

    async def focus_tab(
        self,
        *,
        tab_id: int | None = None,
        url: str | None = None,
        domain: str | None = None,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
        focus_window: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"focusWindow": focus_window}
        if tab_id is not None:
            params["tabId"] = int(tab_id)
        if url:
            params["url"] = url
        if domain:
            params["domain"] = domain
        if prefer_pwa is not None:
            params["preferPwa"] = prefer_pwa
        if title_hint:
            params["titleHint"] = title_hint

        res = await self.call("tabs.focus", params)
        ok = bool(res.get("ok"))
        tab_dict = res.get("tab") if isinstance(res.get("tab"), dict) else {}
        resolved_id = res.get("tab_id", tab_dict.get("id"))
        if ok and isinstance(resolved_id, int) and not isinstance(resolved_id, bool):
            with self._cache_lock:
                self._last_tab_id = resolved_id
        return {
            "ok": ok,
            "transport": "mv3_extension",
            "status": str(res.get("status") or ("focused" if ok else "target_not_found")),
            "tab_id": resolved_id,
            "target_id": str(resolved_id) if resolved_id is not None else None,
            "url": str(tab_dict.get("url") or ""),
            "title": str(tab_dict.get("title") or ""),
            "is_pwa": bool(tab_dict.get("isPwa", tab_dict.get("windowType") == "app")),
            "verification_scope": "browser_dom",
            "goal_verified": ok,
        }

    async def close_tab(
        self,
        *,
        tab_id: int | None = None,
        url: str | None = None,
        domain: str | None = None,
        prefer_pwa: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if tab_id is not None:
            params["tabId"] = int(tab_id)
        if url:
            params["url"] = url
        if domain:
            params["domain"] = domain
        if prefer_pwa is not None:
            params["preferPwa"] = prefer_pwa
        res = await self.call("tabs.close", params)
        ok = bool(res.get("ok"))
        return {
            "ok": ok,
            "transport": "mv3_extension",
            "status": str(res.get("status") or ("closed" if ok else "target_not_found")),
            "tab_id": res.get("tab_id"),
            "verification_scope": "browser_dom",
            "goal_verified": ok,
        }

    async def navigate(
        self,
        url: str,
        *,
        prefer_pwa: bool = False,
        create_if_missing: bool = True,
        settle_timeout_s: float = DEFAULT_EXT_NAV_SETTLE_TIMEOUT_S,
        activate: bool = False,
        focus_window: bool = False,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        """Navigate a matched PWA or regular browser tab via the MV3 extension."""
        params: dict[str, Any] = {
            "url": url,
            "preferPwa": prefer_pwa,
            "createIfMissing": create_if_missing,
            "activate": activate,
            "focusWindow": focus_window,
            "settleTimeoutMs": int(max(0.1, settle_timeout_s) * 1000),
        }
        if tab_id is not None:
            params["tabId"] = int(tab_id)

        try:
            res = await self.call(
                "tabs.navigate",
                params,
                timeout=max(self._command_timeout, settle_timeout_s + 2.0),
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "restricted_page",
                "url": exc.url or url,
                "requested_url": url,
                "error": str(exc),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        ok = bool(res.get("ok"))
        if not ok:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": str(res.get("status") or "target_not_found"),
                "url": str(res.get("url") or url),
                "requested_url": url,
                "title": str(res.get("title") or ""),
                "target_id": str(res["tab_id"]) if res.get("tab_id") is not None else None,
                "tab_id": res.get("tab_id"),
                "is_pwa": bool(res.get("is_pwa", prefer_pwa)),
                "message": str(res.get("message") or res.get("error") or ""),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        before_url = str(res.get("before_url") or "")
        before_title = str(res.get("before_title") or "")
        final_url = str(res.get("after_url") or res.get("url") or url)
        final_title = str(res.get("after_title") or res.get("title") or "")
        resolved_tab_id = res.get("tab_id")
        if isinstance(resolved_tab_id, int):
            with self._cache_lock:
                self._last_tab_id = resolved_tab_id

        raw_nav_verified = res.get("navigation_verified")
        if isinstance(raw_nav_verified, bool):
            nav_verified = raw_nav_verified
        else:
            nav_verified = bool(
                not _is_unverified_nav_url(final_url)
                and (
                    (final_url and final_url != before_url)
                    or (final_title and final_title != before_title)
                )
            )
        state_diff = {
            "changed": (before_url != final_url) or (before_title != final_title),
            "window_changed": False,
            "url_changed": before_url != final_url,
            "title_changed": before_title != final_title,
            "before": {"url": before_url, "title": before_title},
            "after": {"url": final_url, "title": final_title},
        }
        return {
            "ok": True,
            "transport": "mv3_extension",
            "status": "navigated",
            "url": final_url,
            "requested_url": url,
            "title": final_title,
            "target_id": str(resolved_tab_id) if resolved_tab_id is not None else None,
            "tab_id": resolved_tab_id,
            "is_pwa": bool(res.get("is_pwa", False)),
            "before_url": before_url,
            "before_title": before_title,
            "after_url": final_url,
            "after_title": final_title,
            "navigation_verified": nav_verified,
            "verification_scope": "browser_dom",
            "goal_verified": nav_verified,
            "state_diff": state_diff,
        }

    async def open_or_focus_url(
        self,
        url: str,
        *,
        prefer_pwa: bool = False,
        reuse_existing: bool = True,
        create_if_missing: bool = True,
        focus_window: bool = True,
        settle_timeout_s: float = DEFAULT_EXT_NAV_SETTLE_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Open or reuse an existing HTTP(S) tab/PWA matching URL/domain."""
        if not _is_http_url(url):
            raise ValueError(
                f"open_or_focus_url only supports http:// and https:// URLs, got {url!r}."
            )
        clean_url = url.strip()
        params = {
            "url": clean_url,
            "preferPwa": prefer_pwa,
            "reuseExisting": reuse_existing,
            "createIfMissing": create_if_missing,
            "active": True,
            "focusWindow": focus_window,
            "settleTimeoutMs": int(max(0.1, settle_timeout_s) * 1000),
        }
        try:
            res = await self.call(
                "tabs.open",
                params,
                timeout=max(self._command_timeout, settle_timeout_s + 2.0),
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "restricted_page",
                "url": exc.url or clean_url,
                "requested_url": clean_url,
                "error": str(exc),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        ok = bool(res.get("ok"))
        if not ok:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": str(res.get("status") or "target_not_found"),
                "url": clean_url,
                "tab_id": None,
                "target_id": None,
                "is_pwa": bool(prefer_pwa),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        before_url = str(res.get("before_url") or "")
        before_title = str(res.get("before_title") or "")
        final_url = str(res.get("after_url") or res.get("url") or clean_url)
        final_title = str(res.get("after_title") or res.get("title") or "")
        resolved_tab_id = res.get("tab_id")
        if isinstance(resolved_tab_id, int):
            with self._cache_lock:
                self._last_tab_id = resolved_tab_id
        raw_nav_verified = res.get("navigation_verified")
        if isinstance(raw_nav_verified, bool):
            nav_verified = raw_nav_verified
        else:
            nav_verified = bool(ok and not _is_unverified_nav_url(final_url))
        state_diff = {
            "changed": (before_url != final_url) or (before_title != final_title),
            "window_changed": False,
            "url_changed": before_url != final_url,
            "title_changed": before_title != final_title,
            "before": {"url": before_url, "title": before_title},
            "after": {"url": final_url, "title": final_title},
        }
        return {
            "ok": True,
            "transport": "mv3_extension",
            "status": str(res.get("status") or "navigated"),
            "reused": bool(res.get("reused", False)),
            "url": final_url,
            "requested_url": clean_url,
            "title": final_title,
            "tab_id": resolved_tab_id,
            "target_id": str(resolved_tab_id) if resolved_tab_id is not None else None,
            "is_pwa": bool(res.get("is_pwa", False)),
            "before_url": before_url,
            "after_url": final_url,
            "before_title": before_title,
            "after_title": final_title,
            "navigation_verified": nav_verified,
            "verification_scope": "browser_dom",
            "goal_verified": nav_verified,
            "state_diff": state_diff,
        }

    async def navigate_history(
        self,
        direction: str = "back",
        *,
        target_id: str | int | None = None,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
        settle_timeout_s: float = DEFAULT_EXT_ACT_SETTLE_TIMEOUT_S,
    ) -> dict[str, Any]:
        dir_norm = (direction or "").strip().lower()
        if dir_norm not in {"back", "forward"}:
            raise ValueError(f"direction must be 'back' or 'forward', got {direction!r}.")

        chosen = await self._resolve_tab(
            target_id=target_id,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
        )
        if chosen is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "no_active_target",
                "direction": dir_norm,
                "error": "No open Chromium page tab found.",
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        try:
            res = await self.call(
                "tabs.history",
                {
                    "tabId": chosen.id,
                    "direction": dir_norm,
                    "settleTimeoutMs": int(max(0.1, settle_timeout_s) * 1000),
                },
                timeout=max(self._command_timeout, settle_timeout_s + 2.0),
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "restricted_page",
                "direction": dir_norm,
                "target_id": chosen.target_id,
                "tab_id": chosen.id,
                "is_pwa": chosen.is_pwa,
                "url": exc.url or chosen.url,
                "title": chosen.title,
                "window_title": chosen.title,
                "error": str(exc),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }
        if not res.get("ok"):
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": str(res.get("status") or "no_history_entry"),
                "direction": dir_norm,
                "target_id": chosen.target_id,
                "tab_id": chosen.id,
                "is_pwa": chosen.is_pwa,
                "url": str(res.get("url") or chosen.url),
                "title": str(res.get("title") or chosen.title),
                "message": str(
                    res.get("message") or f"No {dir_norm} navigation history entry available."
                ),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        before_url = str(res.get("before_url") or chosen.url)
        after_url = str(res.get("after_url") or res.get("url") or before_url)
        before_title = str(res.get("before_title") or chosen.title)
        after_title = str(res.get("after_title") or res.get("title") or before_title)
        changed = (before_url != after_url) or (before_title != after_title)
        with self._cache_lock:
            self._last_tab_id = chosen.id
        state_diff = {
            "changed": changed,
            "window_changed": False,
            "url_changed": before_url != after_url,
            "title_changed": before_title != after_title,
            "before": {"url": before_url, "title": before_title},
            "after": {"url": after_url, "title": after_title},
        }
        return {
            "ok": True,
            "transport": "mv3_extension",
            "status": "navigated",
            "direction": dir_norm,
            "target_id": chosen.target_id,
            "tab_id": chosen.id,
            "is_pwa": chosen.is_pwa,
            "before_url": before_url,
            "after_url": after_url,
            "before_title": before_title,
            "after_title": after_title,
            "url": after_url,
            "title": after_title,
            "navigation_verified": bool(res.get("navigation_verified", changed)),
            "verification_scope": "browser_dom",
            "goal_verified": bool(res.get("navigation_verified", changed)),
            "state_diff": state_diff,
        }

    async def get_active_page_state(
        self,
        target_id: str | int | None = None,
        *,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
    ) -> dict[str, Any]:
        chosen = await self._resolve_tab(
            target_id=target_id,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
        )
        if chosen is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "no_active_target",
                "url": "",
                "title": "",
                "target_id": None,
                "tab_id": None,
                "is_pwa": False,
            }
        return {
            "ok": True,
            "transport": "mv3_extension",
            "status": "ok",
            "url": chosen.url,
            "title": chosen.title,
            "target_id": chosen.target_id,
            "tab_id": chosen.id,
            "is_pwa": chosen.is_pwa,
        }

    async def snapshot(
        self,
        target_id: str | int | None = None,
        *,
        max_elements: int = DEFAULT_MAX_SNAPSHOT_ELEMENTS,
        max_chars: int = DEFAULT_MAX_SNAPSHOT_CHARS,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
        interactive_only: bool = False,
    ) -> dict[str, Any]:
        """Capture an on-demand ``b1..bN`` DOM snapshot via ``dom.snapshot``."""
        clamped_max = max(1, min(150, int(max_elements)))
        char_budget = max(500, int(max_chars))

        chosen = await self._resolve_tab(
            target_id=target_id,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
        )
        if chosen is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": "no_active_target",
                "window_title": "",
                "count": 0,
                "element_count": 0,
                "elements": [],
                "message": "No open Chromium page tab found.",
            }

        try:
            res = await self.call(
                "dom.snapshot",
                {
                    "tabId": chosen.id,
                    "maxElements": clamped_max,
                    "interactiveOnly": interactive_only,
                },
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": "restricted_page",
                "target_id": chosen.target_id,
                "tab_id": chosen.id,
                "is_pwa": chosen.is_pwa,
                "url": exc.url or chosen.url,
                "title": chosen.title,
                "window_title": chosen.title,
                "count": 0,
                "element_count": 0,
                "elements": [],
                "error": str(exc),
            }

        page_url = str(res.get("url") or chosen.url)
        page_title = str(res.get("title") or chosen.title)
        raw_elements = res.get("elements") or []
        truncated = bool(res.get("truncated", False))
        elements: list[dict[str, Any]] = []
        cached_map: dict[str, CachedExtensionRef] = {}
        used_chars = 0

        for item in raw_elements:
            if not isinstance(item, Mapping):
                continue
            if len(elements) >= clamped_max:
                truncated = True
                break
            raw_ref = str(item.get("ref") or "").strip().lower()
            if not re.fullmatch(r"b[0-9]+", raw_ref):
                raw_ref = f"b{len(elements) + 1}"
            role = str(item.get("role") or item.get("tag") or "element").strip().lower()
            tag = str(item.get("tag") or "").strip().lower()
            name = _truncate_text(str(item.get("name") or ""), MAX_LABEL_CHARS)
            raw_val = item.get("value")
            value = (
                _truncate_text(str(raw_val), MAX_VALUE_CHARS)
                if raw_val is not None and str(raw_val).strip()
                else None
            )
            disabled = bool(item.get("disabled", False))
            enabled = not disabled
            focused = bool(item.get("focused", False))
            checked = item.get("checked") if isinstance(item.get("checked"), bool) else None
            href = str(item["href"]) if isinstance(item.get("href"), str) and item["href"] else None
            rect = item.get("rect") if isinstance(item.get("rect"), Mapping) else None

            compact_el: dict[str, Any] = {
                "ref": raw_ref,
                "role": role,
                "tag": tag,
                "name": name,
                "enabled": enabled,
                "disabled": disabled,
                "focused": focused,
            }
            if value is not None:
                compact_el["value"] = value
            if checked is not None:
                compact_el["checked"] = checked
            if href is not None:
                compact_el["href"] = href
            if rect is not None:
                compact_el["rect"] = {
                    "x": int(rect.get("x", 0)),
                    "y": int(rect.get("y", 0)),
                    "width": int(rect.get("width", 0)),
                    "height": int(rect.get("height", 0)),
                }

            encoded_len = len(json.dumps(compact_el, ensure_ascii=False))
            if elements and (used_chars + encoded_len) > char_budget:
                truncated = True
                break

            elements.append(compact_el)
            used_chars += encoded_len
            cached_map[raw_ref] = CachedExtensionRef(
                ref=raw_ref,
                tab_id=chosen.id,
                role=role,
                tag=tag,
                name=name,
                value=value,
                url=page_url,
                title=page_title,
                is_pwa=chosen.is_pwa,
                disabled=disabled,
                focused=focused,
                href=href,
            )

        snapshot_id = f"ext_snap_{uuid.uuid4().hex[:12]}"
        with self._cache_lock:
            self._refs_by_tab[chosen.id] = dict(cached_map)
            self._latest_refs = dict(cached_map)
            self._last_tab_id = chosen.id
            self._last_snapshot_monotonic = time.perf_counter()

        return {
            "ok": True,
            "transport": "mv3_extension",
            "source": "mv3_extension",
            "status": "ok",
            "snapshot_id": snapshot_id,
            "target_id": chosen.target_id,
            "tab_id": chosen.id,
            "url": page_url,
            "title": page_title,
            "window_title": page_title,
            "is_pwa": chosen.is_pwa,
            "count": len(elements),
            "element_count": len(elements),
            "truncated": truncated,
            "elements": elements,
        }

    def has_cached_ref(self, ref: str, target_id: str | int | None = None) -> bool:
        try:
            norm_ref = _normalize_ref(ref)
        except ValueError:
            return False
        return self._lookup_cached_ref(norm_ref, target_id=target_id) is not None

    def _lookup_cached_ref(
        self,
        norm_ref: str,
        target_id: str | int | None = None,
    ) -> CachedExtensionRef | None:
        with self._cache_lock:
            if target_id is not None:
                tab_id = _parse_optional_tab_id(target_id)
                if tab_id is None:
                    return None
                return self._refs_by_tab.get(tab_id, {}).get(norm_ref)
            return self._latest_refs.get(norm_ref)

    async def act(
        self,
        ref: str,
        action: str = "click",
        *,
        text: str | None = None,
        value: str | None = None,
        key: str | None = None,
        target_id: str | int | None = None,
        delta_x: int = 0,
        delta_y: int = 0,
        direction: str | None = None,
        settle_timeout_s: float = DEFAULT_EXT_ACT_SETTLE_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Execute a background-capable DOM action on a ``b1..bN`` ref."""
        norm_ref = _normalize_ref(ref)
        act_norm = (action or "").strip().lower()
        if act_norm not in VALID_EXTENSION_ACT_ACTIONS:
            raise ValueError(
                f"Unsupported extension action {action!r}. "
                f"Must be one of {sorted(VALID_EXTENSION_ACT_ACTIONS)}."
            )
        eff_text = text if text is not None else value
        if act_norm in {"type", "set_value"} and (
            eff_text is None or not isinstance(eff_text, str)
        ):
            raise ValueError(f"text must be provided as a string for action {act_norm!r}.")
        if act_norm == "press" and (not isinstance(key, str) or not key.strip()):
            raise ValueError("key must be a non-empty string for action 'press'.")
        if act_norm == "select" and (eff_text is None or not isinstance(eff_text, str)):
            raise ValueError("value/text must be provided as a string for action 'select'.")

        cached = self._lookup_cached_ref(norm_ref, target_id=target_id)
        explicit_tab_id = _parse_optional_tab_id(target_id)
        if target_id is not None and explicit_tab_id is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": "stale_ref",
                "stale_ref": True,
                "ref": norm_ref,
                "action": act_norm,
                "error": (f"Target ID {target_id!r} is not a numeric MV3 extension tab ID."),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }
        if cached is None and explicit_tab_id is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": "stale_ref",
                "stale_ref": True,
                "ref": norm_ref,
                "action": act_norm,
                "error": (
                    f"Unknown or stale browser ref {ref!r}. Call ui_snapshot() to refresh refs."
                ),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        resolved_tab_id = explicit_tab_id if explicit_tab_id is not None else cached.tab_id  # type: ignore[union-attr]
        params: dict[str, Any] = {
            "tabId": resolved_tab_id,
            "ref": norm_ref,
            "action": act_norm,
            "settleTimeoutMs": int(max(0.08, settle_timeout_s) * 1000),
        }
        if eff_text is not None:
            params["text"] = eff_text
            params["value"] = eff_text
        if key is not None:
            params["key"] = key
        if delta_x:
            params["deltaX"] = int(delta_x)
        if delta_y:
            params["deltaY"] = int(delta_y)
        if direction:
            params["direction"] = direction

        try:
            res = await self.call(
                "dom.act",
                params,
                timeout=max(self._command_timeout, settle_timeout_s + 2.0),
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": "restricted_page",
                "ref": norm_ref,
                "action": act_norm,
                "target_id": str(resolved_tab_id),
                "tab_id": resolved_tab_id,
                "url": exc.url or (cached.url if cached else ""),
                "error": str(exc),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }

        if not res.get("ok"):
            err_status = str(res.get("status") or "error")
            fail_payload: dict[str, Any] = {
                "ok": False,
                "transport": "mv3_extension",
                "source": "mv3_extension",
                "status": err_status,
                "ref": norm_ref,
                "action": act_norm,
                "target_id": str(resolved_tab_id),
                "tab_id": resolved_tab_id,
                "error": str(res.get("error") or f"Extension dom.act failed for {norm_ref}."),
                "verification_scope": "browser_dom",
                "goal_verified": False,
            }
            if err_status == "stale_ref":
                fail_payload["stale_ref"] = True
            return fail_payload

        before_url = str(res.get("before_url") or (cached.url if cached else ""))
        after_url = str(res.get("after_url") or res.get("url") or before_url)
        before_title = str(res.get("before_title") or (cached.title if cached else ""))
        after_title = str(res.get("after_title") or res.get("title") or before_title)
        url_changed = before_url != after_url
        title_changed = before_title != after_title
        nav_verified = bool(res.get("navigation_verified") or url_changed)
        dom_changed = bool(res.get("dom_changed") or nav_verified or title_changed)

        with self._cache_lock:
            self._last_tab_id = resolved_tab_id

        state_diff = {
            "changed": dom_changed,
            "window_changed": False,
            "url_changed": url_changed,
            "title_changed": title_changed,
            "dom_changed": dom_changed,
            "before": {"url": before_url, "title": before_title},
            "after": {"url": after_url, "title": after_title},
        }
        return {
            "ok": True,
            "transport": "mv3_extension",
            "source": "mv3_extension",
            "status": "completed",
            "ref": norm_ref,
            "action": act_norm,
            "role": str(res.get("role") or (cached.role if cached else "")),
            "name": str(res.get("name") or (cached.name if cached else "")),
            "method": f"ext_{act_norm}",
            "target_id": str(resolved_tab_id),
            "tab_id": resolved_tab_id,
            "is_pwa": bool(res.get("is_pwa", cached.is_pwa if cached else False)),
            "before_url": before_url,
            "after_url": after_url,
            "before_title": before_title,
            "after_title": after_title,
            "url": after_url,
            "title": after_title,
            "value": res.get("value"),
            "checked": res.get("checked"),
            "dom_changed": dom_changed,
            "navigation_verified": nav_verified,
            "verification_scope": "browser_dom",
            "goal_verified": dom_changed,
            "state_diff": state_diff,
        }

    async def read_text(
        self,
        target_id: str | int | None = None,
        *,
        max_chars: int = 8000,
        prefer_pwa: bool | None = None,
        title_hint: str | None = None,
    ) -> dict[str, Any]:
        """Extract clean visible page text in the background without stealing OS focus."""
        chosen = await self._resolve_tab(
            target_id=target_id,
            prefer_pwa=prefer_pwa,
            title_hint=title_hint,
        )
        if chosen is None:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "no_active_target",
                "text": "",
                "char_count": 0,
                "truncated": False,
            }
        try:
            res = await self.call(
                "dom.read_text",
                {"tabId": chosen.id, "maxChars": max(200, min(50000, int(max_chars)))},
            )
        except ExtensionRestrictedPageError as exc:
            return {
                "ok": False,
                "transport": "mv3_extension",
                "status": "restricted_page",
                "target_id": chosen.target_id,
                "tab_id": chosen.id,
                "is_pwa": chosen.is_pwa,
                "url": exc.url or chosen.url,
                "title": chosen.title,
                "window_title": chosen.title,
                "error": str(exc),
                "text": "",
                "char_count": 0,
                "truncated": False,
            }
        text = str(res.get("text") or "")
        return {
            "ok": True,
            "transport": "mv3_extension",
            "status": "ok",
            "target_id": chosen.target_id,
            "tab_id": chosen.id,
            "is_pwa": chosen.is_pwa,
            "url": str(res.get("url") or chosen.url),
            "title": str(res.get("title") or chosen.title),
            "text": text,
            "char_count": len(text),
            "truncated": bool(res.get("truncated", False)),
        }


# ---------------------------------------------------------------------------
# Process-wide default ExtensionBridge reference (never auto-binds on access)
# ---------------------------------------------------------------------------

_DEFAULT_EXT_BRIDGE: ExtensionBridge | None = None
_DEFAULT_EXT_LOCK = threading.Lock()


def get_default_extension_bridge() -> ExtensionBridge | None:
    """Return the active process-wide ``ExtensionBridge`` if registered, else ``None``."""
    with _DEFAULT_EXT_LOCK:
        return _DEFAULT_EXT_BRIDGE


def set_default_extension_bridge(bridge: ExtensionBridge | None) -> None:
    """Register or clear the process-wide ``ExtensionBridge`` used by ``CDPBridge``."""
    global _DEFAULT_EXT_BRIDGE
    with _DEFAULT_EXT_LOCK:
        _DEFAULT_EXT_BRIDGE = bridge
