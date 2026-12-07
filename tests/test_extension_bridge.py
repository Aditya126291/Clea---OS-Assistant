"""Deterministic unit and local-loopback WebSocket tests for the MV3 browser extension bridge.

Uses ephemeral localhost port 0, tmp_path token files, and an in-process simulated MV3 extension
client over real loopback WebSockets — zero real Chrome, zero %LOCALAPPDATA%\\clea writes, and
zero port 8768 processes.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import InvalidStatus

from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon
from clea.core.protocol import (
    OsOpenUrlRequest,
    OsUiActRequest,
    OsUiSnapshotRequest,
    RequestFrame,
)
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk
from clea.tools import windows_os
from clea.tools.cdp_bridge import (
    CDP_REMOTE_DEBUGGING_HINT,
    CDPBridge,
    has_explicit_default_cdp_bridge,
    set_default_cdp_bridge,
)
from clea.tools.extension_bridge import (
    EXT_PROTOCOL_NAME,
    ExtensionBridge,
    ExtensionTabInfo,
    ExtensionUnavailableError,
    _remote_peer_is_loopback,
    extension_bridge_port_from_env,
    extension_client_subprotocols,
    get_default_extension_bridge,
    is_valid_extension_origin,
    load_or_create_extension_token,
    set_default_extension_bridge,
)
from clea.tools.guards import MediaSessionState, WindowContext
from clea.tools.registry import AuditLogger, ToolRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTENSION_DIR = REPO_ROOT / "extension"
VALID_EXT_ORIGIN = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


# ===========================================================================
# Simulated MV3 Extension Client (talks JSON-RPC over localhost WebSocket)
# ===========================================================================


class FakeMV3ExtensionClient:
    """In-process MV3 extension double handling JSON-RPC over a real loopback WS."""

    def __init__(self, *, browser: str = "chrome", version: str = "0.1.0") -> None:
        self.browser = browser
        self.version = version
        self.tabs: dict[int, dict[str, Any]] = {
            101: {
                "id": 101,
                "windowId": 10,
                "windowType": "app",
                "windowState": "normal",
                "title": "YouTube",
                "url": "https://www.youtube.com/",
                "active": True,
                "focused": False,
                "audible": False,
                "isPwa": True,
                "history": [
                    {"url": "https://www.youtube.com/", "title": "YouTube"},
                ],
                "history_idx": 0,
                "elements": [
                    {
                        "ref": "b1",
                        "role": "link",
                        "tag": "a",
                        "name": "Watch Later",
                        "value": None,
                        "checked": None,
                        "disabled": False,
                        "focused": False,
                        "href": "https://www.youtube.com/playlist?list=WL",
                        "rect": {"x": 16, "y": 120, "width": 140, "height": 32},
                    },
                    {
                        "ref": "b2",
                        "role": "searchbox",
                        "tag": "input",
                        "name": "Search",
                        "value": "",
                        "checked": None,
                        "disabled": False,
                        "focused": False,
                        "href": None,
                        "rect": {"x": 280, "y": 12, "width": 420, "height": 36},
                    },
                    {
                        "ref": "b3",
                        "role": "button",
                        "tag": "button",
                        "name": "Dead Button",
                        "value": None,
                        "checked": None,
                        "disabled": False,
                        "focused": False,
                        "href": None,
                        "rect": {"x": 720, "y": 12, "width": 64, "height": 36},
                    },
                ],
                "text": "YouTube Home Feed\nWatch Later\nRecommended videos for you.",
            },
            202: {
                "id": 202,
                "windowId": 20,
                "windowType": "normal",
                "windowState": "normal",
                "title": "Subscriptions - YouTube",
                "url": "https://www.youtube.com/feed/subscriptions",
                "active": True,
                "focused": True,
                "audible": True,
                "isPwa": False,
                "history": [
                    {"url": "https://www.youtube.com/", "title": "YouTube"},
                    {
                        "url": "https://www.youtube.com/feed/subscriptions",
                        "title": "Subscriptions - YouTube",
                    },
                ],
                "history_idx": 1,
                "elements": [
                    {
                        "ref": "b1",
                        "role": "button",
                        "tag": "button",
                        "name": "Play All",
                        "value": None,
                        "checked": None,
                        "disabled": False,
                        "focused": False,
                        "href": None,
                        "rect": {"x": 40, "y": 90, "width": 100, "height": 34},
                    }
                ],
                "text": "Subscriptions feed content.",
            },
        }
        self.received_methods: list[tuple[str, dict[str, Any]]] = []
        self.hang_methods: set[str] = set()
        self.force_restricted_tabs: set[int] = set()
        self._ws: Any = None
        self._task: asyncio.Task[None] | None = None
        self._next_tab_id = 300

    async def connect(
        self,
        port: int,
        token: str,
        *,
        origin: str | None = VALID_EXT_ORIGIN,
        use_bearer_header: bool = False,
        send_hello: bool = True,
    ) -> None:
        url = f"ws://127.0.0.1:{port}"
        kwargs: dict[str, Any] = {}
        headers: dict[str, str] = {}
        if origin is not None:
            kwargs["origin"] = origin
        if use_bearer_header:
            headers["Authorization"] = f"Bearer {token}"
        else:
            kwargs["subprotocols"] = extension_client_subprotocols(token)
        if headers:
            kwargs["additional_headers"] = headers

        self._ws = await ws_connect(url, **kwargs)
        if send_hello:
            await self._ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "bridge.hello",
                        "params": {"version": self.version, "browser": self.browser},
                    }
                )
            )
        self._task = asyncio.create_task(self._loop())
        await asyncio.sleep(0.02)

    async def disconnect(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        await asyncio.sleep(0.02)

    async def _loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                req_id = msg.get("id")
                method = msg.get("method")
                params = msg.get("params") or {}
                if not isinstance(method, str):
                    continue
                self.received_methods.append((method, dict(params)))
                if method in self.hang_methods:
                    continue
                try:
                    result = self._handle(method, params)
                    if req_id is not None:
                        await self._ws.send(
                            json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result})
                        )
                except _FakeRpcError as exc:
                    if req_id is not None:
                        await self._ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": exc.code,
                                        "message": exc.message,
                                        "data": exc.data,
                                    },
                                }
                            )
                        )
        except Exception:
            pass

    def _is_restricted(self, url: str) -> bool:
        low = (url or "").strip().lower()
        return low.startswith(
            (
                "chrome://",
                "edge://",
                "about:",
                "https://chromewebstore.google.com",
                "https://chrome.google.com/webstore",
            )
        )

    def _handle(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "bridge.ping":
            return {"pong": True, "browser": self.browser}

        if method == "tabs.list":
            return {"tabs": [self._public_tab(t) for t in self.tabs.values()]}

        if method == "tabs.focus":
            tid = params.get("tabId")
            tab = self.tabs.get(tid) if isinstance(tid, int) else None
            if tab is None:
                return {"ok": False, "status": "target_not_found"}
            for t in self.tabs.values():
                t["focused"] = t["id"] == tab["id"]
            return {
                "ok": True,
                "status": "focused",
                "tab_id": tab["id"],
                "tab": self._public_tab(tab),
            }

        if method == "tabs.close":
            tid = params.get("tabId")
            if isinstance(tid, int) and tid in self.tabs:
                removed = self.tabs.pop(tid)
                return {"ok": True, "status": "closed", "tab_id": removed["id"]}
            return {"ok": False, "status": "target_not_found"}

        if method in {"tabs.navigate", "tabs.open"}:
            url = str(params.get("url") or "")
            if self._is_restricted(url):
                raise _FakeRpcError("restricted_page", f"Restricted URL: {url}", {"url": url})
            prefer_pwa = params.get("preferPwa")
            tid = params.get("tabId")
            chosen = self.tabs.get(tid) if isinstance(tid, int) else None
            if chosen is None:
                pool = [
                    t
                    for t in self.tabs.values()
                    if (prefer_pwa is None)
                    or (prefer_pwa is True and t["isPwa"])
                    or (prefer_pwa is False and not t["isPwa"])
                ]
                for cand in pool:
                    if "youtube.com" in url and "youtube.com" in cand["url"]:
                        chosen = cand
                        break
                if chosen is None and method == "tabs.navigate" and prefer_pwa is False and pool:
                    chosen = pool[0]

            if chosen is None:
                if params.get("createIfMissing") is False:
                    return {"ok": False, "status": "target_not_found", "url": url, "tab_id": None}
                self._next_tab_id += 1
                new_id = self._next_tab_id
                chosen = {
                    "id": new_id,
                    "windowId": 20,
                    "windowType": "normal",
                    "windowState": "normal",
                    "title": f"Opened: {url}",
                    "url": url,
                    "active": True,
                    "focused": True,
                    "audible": False,
                    "isPwa": False,
                    "history": [{"url": url, "title": f"Opened: {url}"}],
                    "history_idx": 0,
                    "elements": [],
                    "text": "",
                }
                self.tabs[new_id] = chosen
                return {
                    "ok": True,
                    "status": "opened" if method == "tabs.open" else "navigated",
                    "reused": False,
                    "tab_id": new_id,
                    "window_id": 20,
                    "windowType": "normal",
                    "is_pwa": False,
                    "before_url": "",
                    "before_title": "",
                    "after_url": url,
                    "after_title": chosen["title"],
                    "url": url,
                    "title": chosen["title"],
                    "navigation_verified": True,
                }

            before_url = chosen["url"]
            before_title = chosen["title"]
            new_title = "Watch Later - YouTube" if "list=WL" in url else f"Page: {url}"
            chosen["url"] = url
            chosen["title"] = new_title
            chosen["history"] = chosen["history"][: chosen["history_idx"] + 1]
            chosen["history"].append({"url": url, "title": new_title})
            chosen["history_idx"] = len(chosen["history"]) - 1
            return {
                "ok": True,
                "status": "navigated",
                "reused": True,
                "tab_id": chosen["id"],
                "window_id": chosen["windowId"],
                "windowType": chosen["windowType"],
                "is_pwa": chosen["isPwa"],
                "before_url": before_url,
                "before_title": before_title,
                "after_url": url,
                "after_title": new_title,
                "url": url,
                "title": new_title,
                "navigation_verified": True,
            }

        if method == "tabs.history":
            tid = params.get("tabId")
            direction = params.get("direction", "back")
            tab = self.tabs.get(tid)
            if tab is None:
                return {"ok": False, "status": "no_active_target"}
            if tid in self.force_restricted_tabs or self._is_restricted(tab["url"]):
                raise _FakeRpcError(
                    "restricted_page",
                    f"Cannot navigate history on restricted page: {tab['url']}",
                    {"url": tab["url"], "tab_id": tid},
                )
            nxt = tab["history_idx"] - 1 if direction == "back" else tab["history_idx"] + 1
            if nxt < 0 or nxt >= len(tab["history"]):
                return {
                    "ok": False,
                    "status": "no_history_entry",
                    "url": tab["url"],
                    "title": tab["title"],
                }
            before_url, before_title = tab["url"], tab["title"]
            tab["history_idx"] = nxt
            entry = tab["history"][nxt]
            tab["url"], tab["title"] = entry["url"], entry["title"]
            return {
                "ok": True,
                "status": "navigated",
                "direction": direction,
                "tab_id": tab["id"],
                "is_pwa": tab["isPwa"],
                "before_url": before_url,
                "after_url": tab["url"],
                "before_title": before_title,
                "after_title": tab["title"],
                "url": tab["url"],
                "title": tab["title"],
                "navigation_verified": tab["url"] != before_url,
            }

        if method == "dom.snapshot":
            tid = params.get("tabId")
            tab = self.tabs.get(tid)
            if tab is None:
                raise _FakeRpcError("tab_not_found", f"No tab {tid}")
            if tid in self.force_restricted_tabs or self._is_restricted(tab["url"]):
                raise _FakeRpcError(
                    "restricted_page",
                    f"Cannot snapshot restricted page: {tab['url']}",
                    {"url": tab["url"], "tab_id": tid},
                )
            return {
                "ok": True,
                "tab_id": tab["id"],
                "is_pwa": tab["isPwa"],
                "url": tab["url"],
                "title": tab["title"],
                "elements": list(tab["elements"]),
                "truncated": False,
            }

        if method == "dom.act":
            tid = params.get("tabId")
            tab = self.tabs.get(tid)
            if tab is None:
                raise _FakeRpcError("tab_not_found", f"No tab {tid}")
            if tid in self.force_restricted_tabs or self._is_restricted(tab["url"]):
                raise _FakeRpcError(
                    "restricted_page",
                    f"Cannot act on restricted page: {tab['url']}",
                    {"url": tab["url"], "tab_id": tid},
                )
            ref = params.get("ref")
            action = params.get("action")
            el = next((e for e in tab["elements"] if e["ref"] == ref), None)
            if el is None:
                return {"ok": False, "status": "stale_ref", "ref": ref, "action": action}

            before_url = tab["url"]
            before_title = tab["title"]
            dom_changed = False
            nav_verified = False

            if action == "click":
                if ref == "b1" and tid == 101:
                    tab["url"] = "https://www.youtube.com/playlist?list=WL"
                    tab["title"] = "Watch Later - YouTube"
                    tab["history"].append({"url": tab["url"], "title": tab["title"]})
                    tab["history_idx"] = len(tab["history"]) - 1
                    dom_changed = True
                    nav_verified = True
                elif ref == "b3" and tid == 101:
                    # Simulate a dead/no-op button click
                    dom_changed = False
                else:
                    dom_changed = True
            elif action in {"set_value", "type", "clear"}:
                val = "" if action == "clear" else str(params.get("text") or "")
                el["value"] = (el.get("value") or "") + val if action == "type" else val
                dom_changed = True
            elif action in {"press", "select", "scroll", "focus", "double_click", "right_click"}:
                dom_changed = True

            return {
                "ok": True,
                "status": "completed",
                "tab_id": tab["id"],
                "ref": ref,
                "action": action,
                "role": el["role"],
                "name": el["name"],
                "before_url": before_url,
                "after_url": tab["url"],
                "before_title": before_title,
                "after_title": tab["title"],
                "url": tab["url"],
                "title": tab["title"],
                "value": el.get("value"),
                "checked": el.get("checked"),
                "dom_changed": dom_changed,
                "navigation_verified": nav_verified,
            }

        if method == "dom.read_text":
            tid = params.get("tabId")
            tab = self.tabs.get(tid)
            if tab is None:
                raise _FakeRpcError("tab_not_found", f"No tab {tid}")
            if tid in self.force_restricted_tabs or self._is_restricted(tab["url"]):
                raise _FakeRpcError(
                    "restricted_page",
                    f"Cannot read text on restricted page: {tab['url']}",
                    {"url": tab["url"], "tab_id": tid},
                )
            text = str(tab.get("text") or "")
            limit = int(params.get("maxChars") or 8000)
            truncated = len(text) > limit
            return {
                "ok": True,
                "tab_id": tab["id"],
                "url": tab["url"],
                "title": tab["title"],
                "text": text[:limit] if truncated else text,
                "truncated": truncated,
            }

        raise _FakeRpcError("method_not_found", f"Unknown method: {method}")

    @staticmethod
    def _public_tab(t: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": t["id"],
            "windowId": t["windowId"],
            "windowType": t["windowType"],
            "windowState": t["windowState"],
            "title": t["title"],
            "url": t["url"],
            "active": t["active"],
            "focused": t["focused"],
            "audible": t["audible"],
            "isPwa": t["isPwa"],
        }


class _FakeRpcError(Exception):
    def __init__(self, code: str, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _MinimalCDPState:
    """Minimal mocked CDP target state to prove automatic fallback when extension is offline."""

    def __init__(self) -> None:
        self.connect_count = 0
        self.clicked_nodes: list[int] = []
        self.navigated_urls: list[str] = []
        self.history_navigated_targets: list[str] = []
        self.targets = {
            "cdp-tab-1": {
                "targetId": "cdp-tab-1",
                "type": "page",
                "url": "chrome://settings/",
                "title": "Settings",
                "is_pwa": False,
                "window_id": 50,
                "window_state": "normal",
                "has_focus": True,
                "ax_nodes": [
                    {
                        "nodeId": "1",
                        "ignored": False,
                        "role": {"value": "button"},
                        "name": {"value": "Privacy and security"},
                        "backendDOMNodeId": 501,
                        "properties": [],
                    }
                ],
            }
        }
        self._sessions: dict[str, str] = {}

    def connector(self) -> Any:
        state = self

        async def _connect(_ws_url: str, *, open_timeout: float = 1.5) -> _MinimalCDPWS:
            state.connect_count += 1
            return _MinimalCDPWS(state)

        return _connect

    def handle(self, frame: dict[str, Any]) -> dict[str, Any]:
        mid = frame["id"]
        method = frame["method"]
        params = frame.get("params") or {}
        sid = frame.get("sessionId")

        if method == "Target.getTargets":
            return {
                "id": mid,
                "result": {
                    "targetInfos": [
                        {
                            "targetId": t["targetId"],
                            "type": "page",
                            "url": t["url"],
                            "title": t["title"],
                        }
                        for t in self.targets.values()
                    ]
                },
            }
        if method == "Browser.getWindowForTarget":
            t = self.targets[params["targetId"]]
            return {
                "id": mid,
                "result": {
                    "windowId": t["window_id"],
                    "bounds": {"windowState": t["window_state"]},
                },
            }
        if method == "Target.attachToTarget":
            new_sid = f"s-{len(self._sessions) + 1}"
            self._sessions[new_sid] = params["targetId"]
            return {"id": mid, "result": {"sessionId": new_sid}}
        if method == "Target.detachFromTarget":
            self._sessions.pop(params.get("sessionId", ""), None)
            return {"id": mid, "result": {}}
        if method == "Target.activateTarget":
            return {"id": mid, "result": {}}

        t = self.targets[self._sessions[sid]]
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            if "innerText" in expr:
                return {
                    "id": mid,
                    "result": {
                        "result": {
                            "type": "string",
                            "value": str(t.get("text") or ""),
                        }
                    },
                }
            return {
                "id": mid,
                "result": {
                    "result": {
                        "type": "object",
                        "value": {
                            "url": t["url"],
                            "title": t["title"],
                            "readyState": "complete",
                            "hasFocus": t["has_focus"],
                            "visibilityState": "visible",
                            "isPwa": t["is_pwa"],
                        },
                    }
                },
            }
        if method == "Page.getNavigationHistory":
            entries = t.get("history") or [
                {"id": 1, "url": t["url"], "title": t["title"]},
            ]
            cur_idx = int(t.get("history_idx", len(entries) - 1))
            return {
                "id": mid,
                "result": {
                    "currentIndex": cur_idx,
                    "entries": list(entries),
                },
            }
        if method == "Page.navigateToHistoryEntry":
            target_entry_id = params.get("entryId")
            entries = t.get("history") or []
            for idx, entry in enumerate(entries):
                if entry.get("id") == target_entry_id:
                    t["history_idx"] = idx
                    t["url"] = entry["url"]
                    t["title"] = entry["title"]
                    self.history_navigated_targets.append(t["targetId"])
                    break
            return {"id": mid, "result": {}}
        if method == "Accessibility.getFullAXTree":
            return {"id": mid, "result": {"nodes": list(t["ax_nodes"])}}
        if method == "DOM.scrollIntoViewIfNeeded":
            return {"id": mid, "result": {}}
        if method == "DOM.getBoxModel":
            return {"id": mid, "result": {"model": {"content": [10, 10, 110, 10, 110, 40, 10, 40]}}}
        if method == "DOM.getContentQuads":
            return {"id": mid, "result": {"quads": [[10, 10, 110, 10, 110, 40, 10, 40]]}}
        if method == "DOM.resolveNode":
            bid = params.get("backendNodeId")
            return {"id": mid, "result": {"object": {"objectId": f"obj-{bid}"}}}
        if method == "Runtime.callFunctionOn":
            self.clicked_nodes.append(1)
            return {"id": mid, "result": {"result": {"type": "boolean", "value": True}}}
        if method == "Input.dispatchMouseEvent":
            if params.get("type") == "mousePressed":
                self.clicked_nodes.append(int(params.get("x", 0)))
            return {"id": mid, "result": {}}
        if method == "Page.navigate":
            self.navigated_urls.append(params["url"])
            t["url"] = params["url"]
            t["title"] = f"CDP: {params['url']}"
            return {"id": mid, "result": {"frameId": "f1"}}
        return {"id": mid, "result": {}}


class _MinimalCDPWS:
    def __init__(self, state: _MinimalCDPState) -> None:
        self._state = state
        self._q: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send(self, data: str) -> None:
        await self._q.put(json.dumps(self._state.handle(json.loads(data))))

    async def recv(self) -> str:
        return await self._q.get()

    async def close(self) -> None:
        self.closed = True


class _StubProvider(LLMProvider):
    provider_name = "stub"

    @property
    def model_name(self) -> str:
        return "stub-model"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[Any],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> Any:
        yield StreamChunk(type="text_delta", text="ok")
        yield StreamChunk(type="done")


class _StubFocusBackend:
    def __init__(self) -> None:
        self._ctx = WindowContext(hwnd=701, title="YouTube", process_name="chrome.exe", pid=42)

    def get_foreground_context(self) -> WindowContext:
        return self._ctx

    def get_window_context(self, hwnd: int) -> WindowContext:
        return self._ctx

    def is_window_valid(self, hwnd: int) -> bool:
        return True

    def is_minimized(self, hwnd: int) -> bool:
        return False

    def get_extended_frame_bounds(self, hwnd: int) -> tuple[int, int, int, int]:
        return (0, 0, 1280, 720)

    def get_monitor_work_area(self, hwnd: int) -> tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)


class _StubMediaBackend:
    def get_active_session(self, timeout_s: float = 0.5) -> MediaSessionState:
        return MediaSessionState(playback_status="stopped", available=False)


# ===========================================================================
# 1. Security, Token Persistence, Host/Origin & Auth Handshake Validation
# ===========================================================================


@pytest.mark.asyncio
async def test_extension_bridge_host_validation_token_persistence_and_env_parsing(
    tmp_path: Path,
) -> None:
    """Bridge rejects non-loopback bind hosts, persists token only in injectable path."""
    with pytest.raises(ValueError, match="non-loopback"):
        ExtensionBridge(host="0.0.0.0", port=0)
    with pytest.raises(ValueError, match="non-loopback"):
        ExtensionBridge(host="192.168.1.5", port=0)

    assert extension_bridge_port_from_env({"CLEA_EXT_BRIDGE_PORT": "9123"}) == 9123
    assert extension_bridge_port_from_env({"CLEA_EXT_BRIDGE_PORT": "0"}) == 0
    assert extension_bridge_port_from_env({"CLEA_EXT_BRIDGE_PORT": "off"}) is None
    assert extension_bridge_port_from_env({"CLEA_EXT_BRIDGE_PORT": "disabled"}) is None
    assert extension_bridge_port_from_env({}) == 8766

    # Token file is NOT created during __init__, only on start()
    token_path = tmp_path / "ext_auth" / "extension_bridge.token"
    bridge1 = ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path)
    assert not token_path.exists()

    await bridge1.start()
    try:
        assert token_path.is_file()
        tok1 = bridge1.token
        assert len(tok1) >= 32
        assert token_path.read_text(encoding="utf-8").strip() == tok1
        assert bridge1.bound_port > 0
    finally:
        await bridge1.stop()

    # Restart reuses the same persisted per-install token
    tok_reloaded = load_or_create_extension_token(token_path)
    assert tok_reloaded == tok1


@pytest.mark.asyncio
async def test_extension_bridge_auth_rejects_bad_token_origin_host_and_non_loopback_peer(
    tmp_path: Path,
) -> None:
    """Unauthenticated, wrong-token, cross-origin, and bad-Host handshakes are rejected."""
    token_path = tmp_path / "extension_bridge.token"
    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as bridge:
        url = f"ws://127.0.0.1:{bridge.bound_port}"

        # 1. Missing token -> 401
        with pytest.raises(InvalidStatus) as exc_missing:
            await ws_connect(url, origin=VALID_EXT_ORIGIN)
        assert exc_missing.value.response.status_code == 401

        # 2. Wrong token via subprotocol -> 401
        with pytest.raises(InvalidStatus) as exc_wrong_proto:
            await ws_connect(
                url,
                origin=VALID_EXT_ORIGIN,
                subprotocols=extension_client_subprotocols("wrong-token-value-123456"),
            )
        assert exc_wrong_proto.value.response.status_code == 401

        # 3. Wrong token via Authorization Bearer -> 401
        with pytest.raises(InvalidStatus) as exc_wrong_bearer:
            await ws_connect(
                url,
                origin=VALID_EXT_ORIGIN,
                additional_headers={"Authorization": "Bearer wrong-token-value-123456"},
            )
        assert exc_wrong_bearer.value.response.status_code == 401

        # 4. Disallowed web/null/wildcard/malformed origins -> 403 even with valid token
        for bad_origin in (
            "https://evil.example.com",
            "http://127.0.0.1:5173",
            "null",
            "*",
            "chrome-extension://not-32-valid-chars",
        ):
            with pytest.raises(InvalidStatus) as exc_origin:
                await ws_connect(
                    url,
                    origin=bad_origin,
                    subprotocols=extension_client_subprotocols(bridge.token),
                )
            assert exc_origin.value.response.status_code == 403, f"Failed for origin {bad_origin!r}"

        # 5. Non-local Host header (DNS rebinding guard) -> 403
        with pytest.raises(InvalidStatus) as exc_host:
            await ws_connect(
                url,
                origin=VALID_EXT_ORIGIN,
                subprotocols=extension_client_subprotocols(bridge.token),
                additional_headers={"Host": "evil.example.com:8766"},
            )
        assert exc_host.value.response.status_code == 403

        # 6. Defense-in-depth non-loopback peer IP check in _authenticate
        class _FakeRemoteConn:
            remote_address = ("192.168.1.99", 54321)

            def respond(self, status: int, body: str) -> tuple[int, str]:
                return (int(status), body)

        class _FakeReq:
            headers: Any = None

        rejected_peer = bridge._authenticate(_FakeRemoteConn(), _FakeReq())  # type: ignore[arg-type]
        assert rejected_peer == (403, "Forbidden\n")

        # 7. Valid handshake via Sec-WebSocket-Protocol + valid chrome-extension:// origin
        async with ws_connect(
            url,
            origin=VALID_EXT_ORIGIN,
            subprotocols=extension_client_subprotocols(bridge.token),
        ) as ws:
            assert ws.subprotocol == EXT_PROTOCOL_NAME
            await asyncio.sleep(0.02)
            assert bridge.is_connected is True

        await asyncio.sleep(0.02)
        assert bridge.is_connected is False

        # 8. Valid handshake via Authorization: Bearer header
        async with ws_connect(
            url,
            origin=VALID_EXT_ORIGIN,
            additional_headers={"Authorization": f"Bearer {bridge.token}"},
        ) as ws_bearer:
            assert ws_bearer is not None
            await asyncio.sleep(0.02)
            assert bridge.is_connected is True

    # Origin validator unit edge cases
    assert is_valid_extension_origin(VALID_EXT_ORIGIN) is True
    assert is_valid_extension_origin("https://example.com") is False
    assert is_valid_extension_origin("null") is False
    assert (
        is_valid_extension_origin(
            VALID_EXT_ORIGIN,
            allowed_origins=frozenset({VALID_EXT_ORIGIN}),
        )
        is True
    )
    assert (
        is_valid_extension_origin(
            "chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            allowed_origins=frozenset({VALID_EXT_ORIGIN}),
        )
        is False
    )


# ===========================================================================
# 2. Tab/PWA Matching, DOM Snapshot/Act, Restricted Page & Recovery
# ===========================================================================


@pytest.mark.asyncio
async def test_extension_bridge_tabs_pwa_snapshot_act_read_text_and_restricted_page(
    tmp_path: Path,
) -> None:
    """Exercise tabs.list PWA boundaries, dom.snapshot, dom.act, read_text, restricted_page."""
    token_path = tmp_path / "extension_bridge.token"
    ext = FakeMV3ExtensionClient(browser="chrome")

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as bridge:
        await ext.connect(bridge.bound_port, bridge.token)
        try:
            assert bridge.is_connected is True
            assert bridge.browser_name == "chrome"

            # 1. tabs.list returns both PWA app windows and regular tabs
            tabs = await bridge.list_tabs()
            assert len(tabs) == 2
            by_id = {t.id: t for t in tabs}
            assert by_id[101].is_pwa is True
            assert by_id[101].window_type == "app"
            assert by_id[202].is_pwa is False
            assert by_id[202].window_type == "normal"
            assert by_id[202].audible is True

            # Strict PWA vs regular tab matching
            pwa_match = await bridge.find_tab(
                "https://www.youtube.com/playlist?list=WL", prefer_pwa=True
            )
            assert pwa_match is not None and pwa_match.id == 101

            tab_match = await bridge.find_tab(
                "https://www.youtube.com/playlist?list=WL", prefer_pwa=False
            )
            assert tab_match is not None and tab_match.id == 202

            # Never hijack unrelated PWA
            assert await bridge.find_tab("https://example.org/docs", prefer_pwa=True) is None

            # 2. dom.snapshot assigns b1..bN with rect/role/tag/href
            snap = await bridge.snapshot(target_id="101")
            assert snap["ok"] is True
            assert snap["transport"] == "mv3_extension"
            assert snap["tab_id"] == 101
            assert snap["is_pwa"] is True
            assert [(el["ref"], el["role"], el["name"]) for el in snap["elements"]] == [
                ("b1", "link", "Watch Later"),
                ("b2", "searchbox", "Search"),
                ("b3", "button", "Dead Button"),
            ]
            assert snap["elements"][0]["rect"]["width"] == 140

            # 3. dom.act: click (navigates -> goal_verified=True), set_value, press, scroll
            res_click = await bridge.act("b1", "click")
            assert res_click["ok"] is True
            assert res_click["transport"] == "mv3_extension"
            assert res_click["verification_scope"] == "browser_dom"
            assert res_click["navigation_verified"] is True
            assert res_click["goal_verified"] is True
            assert res_click["after_url"] == "https://www.youtube.com/playlist?list=WL"

            res_set = await bridge.act("b2", "set_value", text="ambient synth")
            assert res_set["ok"] is True
            assert res_set["value"] == "ambient synth"
            assert res_set["goal_verified"] is True

            res_press = await bridge.act("b2", "press", key="Enter")
            assert res_press["ok"] is True
            assert res_press["goal_verified"] is True

            res_scroll = await bridge.act("b2", "scroll", delta_y=400)
            assert res_scroll["ok"] is True
            assert res_scroll["goal_verified"] is True

            # Honest verification: dead button click with no DOM/URL/title change -> False
            res_noop = await bridge.act("b3", "click")
            assert res_noop["ok"] is True
            assert res_noop["dom_changed"] is False
            assert res_noop["goal_verified"] is False

            # Stale ref -> structured failure with goal_verified=False
            res_stale = await bridge.act("b99", "click")
            assert res_stale["ok"] is False
            assert res_stale["status"] == "stale_ref"
            assert res_stale["goal_verified"] is False

            # 4. dom.read_text extracts clean main page text
            txt = await bridge.read_text(target_id="101")
            assert txt["ok"] is True
            assert "Watch Later" in txt["text"]

            # 5. tabs.open / open_or_focus_url rejects non-http(s) and reuses existing tab
            with pytest.raises(ValueError, match="http:// and https://"):
                await bridge.open_or_focus_url("javascript:alert(1)")
            opened = await bridge.open_or_focus_url(
                "https://www.youtube.com/playlist?list=WL", prefer_pwa=False
            )
            assert opened["ok"] is True
            assert opened["reused"] is True
            assert opened["tab_id"] == 202
            assert opened["goal_verified"] is True

            # 6. restricted_page error returned cleanly without uncaught exception
            ext.force_restricted_tabs.add(202)
            restricted_snap = await bridge.snapshot(target_id="202")
            assert restricted_snap["ok"] is False
            assert restricted_snap["status"] == "restricted_page"
            restricted_nav = await bridge.navigate("chrome://settings")
            assert restricted_nav["ok"] is False
            assert restricted_nav["status"] == "restricted_page"
            assert restricted_nav["goal_verified"] is False
        finally:
            await ext.disconnect()


@pytest.mark.asyncio
async def test_extension_bridge_timeout_and_mid_flight_disconnect_recovery(tmp_path: Path) -> None:
    """In-flight calls fail fast on timeout/disconnect and recover cleanly after reconnect."""
    token_path = tmp_path / "extension_bridge.token"
    ext = FakeMV3ExtensionClient(browser="chrome")

    async with ExtensionBridge(
        host="127.0.0.1",
        port=0,
        token_file=token_path,
        command_timeout=0.25,
    ) as bridge:
        await ext.connect(bridge.bound_port, bridge.token)
        try:
            # 1. Request timeout cleans up pending future
            ext.hang_methods.add("tabs.list")
            with pytest.raises(TimeoutError, match="timed out"):
                await bridge.call("tabs.list", timeout=0.15)
            assert len(bridge._pending) == 0

            # 2. Disconnect mid-request immediately wakes waiting caller (does not hang for 5s)
            call_task = asyncio.create_task(bridge.call("tabs.list", timeout=5.0))
            await asyncio.sleep(0.05)
            await ext.disconnect()
            with pytest.raises(ExtensionUnavailableError):
                await call_task
            assert bridge.is_connected is False

            # 3. Reconnect restores full RPC functionality
            ext.hang_methods.clear()
            await ext.connect(bridge.bound_port, bridge.token)
            assert bridge.is_connected is True
            tabs = await bridge.list_tabs()
            assert len(tabs) == 2

            # 4. Superseding an active connection with a fresh connection keeps bridge connected
            ext2 = FakeMV3ExtensionClient(browser="edge", version="0.2.0")
            await ext2.connect(bridge.bound_port, bridge.token)
            try:
                assert bridge.is_connected is True
                assert bridge.browser_name == "edge"
                assert bridge.extension_version == "0.2.0"
                tabs2 = await bridge.list_tabs()
                assert len(tabs2) == 2
            finally:
                await ext2.disconnect()
        finally:
            await ext.disconnect()


# ===========================================================================
# 3. CDPBridge Routing Priority, Cross-Loop Sync & Automatic CDP Fallback
# ===========================================================================


@pytest.mark.asyncio
async def test_cdp_bridge_prefers_extension_when_connected_and_falls_back_to_cdp(
    tmp_path: Path,
) -> None:
    """CDPBridge routes through ExtensionBridge when connected, falls back cleanly to CDP."""
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/fallback-test\n", encoding="utf-8")
    cdp_state = _MinimalCDPState()
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    token_path = tmp_path / "extension_bridge.token"

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as ext_bridge:
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=cdp_state.connector(),
            extension_bridge=ext_bridge,
        )
        try:
            # 1. Disconnected extension -> falls back automatically to CDP
            snap_cdp = await cdp_bridge.cdp_snapshot()
            assert snap_cdp["ok"] is True
            assert snap_cdp["transport"] == "cdp"
            assert cdp_bridge.last_transport == "cdp"
            assert cdp_state.connect_count == 1
            assert snap_cdp["elements"][0]["name"] == "Privacy and security"

            # 2. Connect extension -> routes ALL browser ops via MV3 extension (0 new CDP calls!)
            await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
            assert cdp_bridge.extension_connected is True

            tabs_res = await cdp_bridge.list_tabs()
            assert tabs_res["ok"] is True
            assert tabs_res["transport"] == "mv3_extension"
            assert tabs_res["count"] == 2

            snap_ext = await cdp_bridge.cdp_snapshot(target_id="101")
            assert snap_ext["ok"] is True
            assert snap_ext["transport"] == "mv3_extension"
            assert snap_ext["source"] == "cdp"  # preserves windows_os.py compatibility
            assert snap_ext["elements"][0]["name"] == "Watch Later"

            act_ext = await cdp_bridge.cdp_act("b1", "click")
            assert act_ext["ok"] is True
            assert act_ext["transport"] == "mv3_extension"
            assert act_ext["after_url"] == "https://www.youtube.com/playlist?list=WL"

            nav_ext = await cdp_bridge.open_or_focus_url(
                "https://www.youtube.com/playlist?list=WL", prefer_pwa=False
            )
            assert nav_ext["ok"] is True
            assert nav_ext["transport"] == "mv3_extension"
            assert nav_ext["reused"] is True

            # Cross-loop sync wrapper from worker thread while ExtensionBridge runs on main loop!
            snap_sync = await asyncio.to_thread(cdp_bridge.snapshot_sync, target_id="101")
            assert snap_sync["ok"] is True
            assert snap_sync["transport"] == "mv3_extension"
            assert cdp_state.connect_count == 1  # Still never re-opened CDP!

            # 3. restricted_page on extension -> seamless automatic fallback to CDP!
            ext_client.force_restricted_tabs.add(202)
            fallback_snap = await cdp_bridge.cdp_snapshot(target_id="202")
            assert fallback_snap["ok"] is True
            assert fallback_snap["transport"] == "cdp"
            assert fallback_snap["elements"][0]["name"] == "Privacy and security"

            # 4. Multi-browser isolation: Chrome extension skipped when preferred_browser="edge"
            edge_snap = await cdp_bridge.cdp_snapshot(preferred_browser="edge")
            assert edge_snap["ok"] is True
            assert edge_snap["transport"] == "cdp"

            # 5. Disconnect extension -> falls back to CDP automatically
            await ext_client.disconnect()
            assert cdp_bridge.extension_connected is False
            after_disconnect_snap = await cdp_bridge.cdp_snapshot()
            assert after_disconnect_snap["ok"] is True
            assert after_disconnect_snap["transport"] == "cdp"
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


@pytest.mark.asyncio
async def test_cdp_bridge_restricted_page_preserves_error_when_cdp_unavailable(
    tmp_path: Path,
) -> None:
    """When extension hits restricted_page and CDP is off, return clear restricted_page payload."""
    port_file = tmp_path / "missing_port"
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    ext_client.force_restricted_tabs.add(202)
    token_path = tmp_path / "extension_bridge.token"

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            legacy_version_url="",
            extension_bridge=ext_bridge,
        )
        try:
            res = await cdp_bridge.cdp_snapshot(target_id="202")
            assert res["ok"] is False
            assert res["status"] == "restricted_page"
            assert res["cdp_available"] is False
            assert CDP_REMOTE_DEBUGGING_HINT in res["hint"]
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


# ===========================================================================
# 4. CleaDaemon Lifecycle Wiring, Busy-Port Resilience & Audit Telemetry
# ===========================================================================


@pytest.mark.asyncio
async def test_daemon_extension_bridge_lifecycle_busy_port_and_audit_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CleaDaemon starts/stops ExtensionBridge, survives busy port, audits transport cleanly."""
    audit_path = tmp_path / "logs" / "audit.jsonl"
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=audit_path))
    agent = AgentLoop(provider=_StubProvider(), registry=registry, memory=memory)

    # 1. Start daemon with ephemeral extension bridge port (0) and mocked desktop hooks
    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        focus_backend=_StubFocusBackend(),
        media_backend=_StubMediaBackend(),
        view_fingerprint_fn=lambda **_kw: None,
        view_settle_seconds=0.0,
    )
    await daemon.start()
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/daemon-audit\n", encoding="utf-8")
    cdp_state = _MinimalCDPState()
    test_cdp = CDPBridge(
        devtools_port_path=port_file,
        env={},
        ws_connector=cdp_state.connector(),
    )
    set_default_cdp_bridge(test_cdp)
    try:
        assert daemon.extension_bridge is not None
        assert daemon.extension_bridge.is_running is True
        assert daemon.extension_bridge.bound_port > 0
        assert get_default_extension_bridge() is daemon.extension_bridge
        assert daemon.extension_bridge.token_file == tmp_path / "extension_bridge.token"
        assert daemon.extension_bridge.token_file.is_file()

        # Connect fake MV3 extension to daemon's live extension bridge
        await ext_client.connect(daemon.extension_bridge.bound_port, daemon.extension_bridge.token)
        assert daemon.extension_bridge.is_connected is True

        # Route os.ui_snapshot, os.ui_act, os.open_url through daemon and verify audit.jsonl
        fake_chrome_win = [
            windows_os.EnumeratedWindow(
                hwnd=701,
                title="YouTube",
                process_name="chrome.exe",
                is_visible=True,
            )
        ]

        class _NoopU32:
            def GetForegroundWindow(self) -> int:
                return 701

            def IsIconic(self, _hwnd: int) -> bool:
                return False

            def ShowWindow(self, _hwnd: int, _cmd: int) -> bool:
                return True

            def SetForegroundWindow(self, _hwnd: int) -> bool:
                return True

        fake_u32 = _NoopU32()
        orig_ui_snapshot = windows_os.ui_snapshot
        orig_ui_act = windows_os.ui_act
        orig_open_url = windows_os.open_url

        def _patched_snapshot(app_name=None, max_elements=60, *, interactive_only=False):
            return orig_ui_snapshot(
                app_name=app_name,
                max_elements=max_elements,
                interactive_only=interactive_only,
                user32=fake_u32,
                window_enumerator=lambda: fake_chrome_win,
            )

        def _patched_act(ref, action="click", value=None, **_kw):
            return orig_ui_act(ref, action, value, user32=fake_u32)

        def _patched_open_url(url, browser=None, **_kw):
            return orig_open_url(
                url,
                browser=browser,
                app_uri_handler_finder=lambda _u: [],
                url_protocol_checker=lambda _s: None,
                app_catalog_fetcher=lambda: [],
                window_enumerator=lambda: fake_chrome_win,
                user32=fake_u32,
                popen_fn=lambda *_a, **_k: None,
                startfile_fn=lambda _u: None,
                desktop_name_fn=lambda: "Default",
            )

        import clea.core.daemon as daemon_mod

        monkeypatch.setattr(daemon_mod, "ui_snapshot", _patched_snapshot)
        monkeypatch.setattr(daemon_mod, "ui_act", _patched_act)
        monkeypatch.setattr(daemon_mod, "open_url", _patched_open_url)

        sent_frames: list[str] = []

        class _FakeConnWS:
            async def send(self, payload: str) -> None:
                sent_frames.append(payload)

        class _FakeConn:
            def __init__(self) -> None:
                self.ws = _FakeConnWS()

        fake_conn = _FakeConn()
        snap_req = OsUiSnapshotRequest(
            id="req-snap-1",
            method="os.ui_snapshot",
            params={"app_name": "YouTube"},
        )
        await daemon._handle_os_ui_snapshot(fake_conn, snap_req)  # type: ignore[arg-type]

        act_req = OsUiActRequest(
            id="req-act-1",
            method="os.ui_act",
            params={"ref": "b2", "action": "set_value", "value": "TOP_SECRET_PASSWORD_123"},
        )
        await daemon._handle_os_ui_act(fake_conn, act_req)  # type: ignore[arg-type]

        open_req = OsOpenUrlRequest(
            id="req-open-1",
            method="os.open_url",
            params={"url": "https://www.youtube.com/playlist?list=WL", "browser": "chrome"},
        )
        await daemon._handle_os_open_url(fake_conn, open_req)  # type: ignore[arg-type]

        # Disconnect extension -> next snapshot falls back to CDP and audits transport="cdp"
        await ext_client.disconnect()
        snap_req_cdp = OsUiSnapshotRequest(
            id="req-snap-2",
            method="os.ui_snapshot",
            params={"app_name": "YouTube"},
        )
        await daemon._handle_os_ui_snapshot(fake_conn, snap_req_cdp)  # type: ignore[arg-type]

        raw_audit = audit_path.read_text(encoding="utf-8")
        # Never leak auth token or typed secret values into audit.jsonl
        assert daemon.extension_bridge.token not in raw_audit
        assert "TOP_SECRET_PASSWORD_123" not in raw_audit

        events = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
        snap_events = [e for e in events if e.get("action") == "os_ui_snapshot"]
        act_events = [e for e in events if e.get("action") == "os_ui_act"]
        open_events = [e for e in events if e.get("action") == "os_open_url"]
        assert len(snap_events) == 2
        assert snap_events[0]["details"]["transport"] == "mv3_extension"
        assert snap_events[1]["details"]["transport"] == "cdp"
        assert act_events and act_events[-1]["details"]["transport"] == "mv3_extension"
        assert act_events[-1]["details"]["goal_verified"] is True
        assert open_events and open_events[-1]["details"]["transport"] == "mv3_extension"
    finally:
        await ext_client.disconnect()
        await daemon.stop()
        set_default_cdp_bridge(None)

    assert get_default_extension_bridge() is None
    assert daemon.extension_bridge.is_running is False

    # 2. Busy port on ExtensionBridge is NON-FATAL to CleaDaemon.start()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        memory2 = MemoryStore(base_dir=tmp_path / "m2" / "memory")
        reg2 = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "m2" / "audit.jsonl"))
        agent2 = AgentLoop(provider=_StubProvider(), registry=reg2, memory=memory2)
        daemon2 = CleaDaemon(
            agent=agent2,
            host="127.0.0.1",
            port=0,
            extension_bridge_port=busy_port,
        )
        await daemon2.start()
        try:
            assert daemon2.bound_port > 0
            assert daemon2.extension_bridge is not None
            assert daemon2.extension_bridge.is_running is False
        finally:
            await daemon2.stop()
    finally:
        blocker.close()


# ===========================================================================
# 5. Static Validation of Extension Manifest & JS Syntax
# ===========================================================================


def test_mv3_extension_manifest_and_js_syntax() -> None:
    """Validate MV3 manifest has zero debugger permission, valid files, and clean JS syntax."""
    manifest_path = EXTENSION_DIR / "manifest.json"
    assert manifest_path.is_file(), f"Missing {manifest_path}"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == 3
    permissions = set(manifest.get("permissions") or [])
    optional_permissions = set(manifest.get("optional_permissions") or [])
    assert "debugger" not in permissions, "Extension MUST NOT request chrome.debugger permission!"
    assert "debugger" not in optional_permissions
    assert {"tabs", "scripting", "activeTab", "storage", "alarms"}.issubset(permissions)
    assert "<all_urls>" in (manifest.get("host_permissions") or [])

    sw_file = manifest["background"]["service_worker"]
    popup_file = manifest["action"]["default_popup"]
    assert (EXTENSION_DIR / sw_file).is_file()
    assert (EXTENSION_DIR / popup_file).is_file()
    assert (EXTENSION_DIR / "popup.js").is_file()
    popup_html = (EXTENSION_DIR / popup_file).read_text(encoding="utf-8")
    assert "popup.js" in popup_html

    # Syntax check both JS files using node --check
    node_exe = shutil.which("node")
    assert node_exe is not None, "node executable is required for JS syntax verification"
    for js_name in ("background.js", "popup.js"):
        proc = subprocess.run(
            [node_exe, "--check", str(EXTENSION_DIR / js_name)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {js_name}: {proc.stderr}"


def test_mv3_background_js_runtime_dispatch_and_restricted_pages_in_node() -> None:
    """Execute extension/background.js inside Node vm with mocked chrome.* APIs."""
    node_exe = shutil.which("node")
    assert node_exe is not None
    bg_path = str(EXTENSION_DIR / "background.js")

    harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const windowsUpdateCalls = [];
const tabsUpdateCalls = [];
const wsInstances = [];
const sentFrames = [];

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  constructor(url, protocols) {
    this.url = url;
    this.protocols = protocols;
    this.readyState = FakeWebSocket.OPEN;
    wsInstances.push(this);
    setTimeout(() => { if (this.onopen) this.onopen(); }, 0);
  }
  send(data) { sentFrames.push(JSON.parse(data)); }
  close() { this.readyState = FakeWebSocket.CLOSED; }
}

const mockWindows = [
  {
    id: 10,
    type: "app",
    state: "normal",
    focused: false,
    tabs: [
      {
        id: 101, windowId: 10, title: "YouTube", url: "https://www.youtube.com/",
        active: true, audible: false, index: 0, incognito: false,
      },
    ],
  },
  {
    id: 20,
    type: "normal",
    state: "normal",
    focused: true,
    tabs: [
      {
        id: 202, windowId: 20, title: "Settings", url: "chrome://settings/",
        active: true, audible: false, index: 0, incognito: false,
      },
      {
        id: 203, windowId: 20, title: "Docs", url: "https://example.org/docs",
        active: false, audible: false, index: 1, incognito: false,
      },
      {
        id: 204, windowId: 20, title: "Web Store",
        url: "https://chromewebstore.google.com/detail/xyz",
        active: false, audible: false, index: 2, incognito: false,
      },
    ],
  },
];

function findRawTab(tabId) {
  for (const w of mockWindows) {
    for (const t of w.tabs) {
      if (t.id === tabId) return { tab: t, win: w };
    }
  }
  throw new Error(`No tab with id: ${tabId}`);
}

const ctx = {
  console,
  URL,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  navigator: { userAgent: "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36" },
  WebSocket: FakeWebSocket,
  chrome: {
    storage: {
      local: {
        get: async () => ({ bridgeToken: "tok_secret_1234567890abcdef", bridgePort: 8766 }),
        set: async () => {},
        remove: async () => {},
      },
    },
    alarms: {
      create: () => {},
      onAlarm: { addListener: () => {} },
    },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
    windows: {
      getAll: async () => mockWindows,
      get: async (wid) => mockWindows.find((w) => w.id === wid),
      update: async (wid, props) => { windowsUpdateCalls.push({ wid, props }); },
    },
    tabs: {
      get: async (tid) => findRawTab(tid).tab,
      update: async (tid, props) => {
        tabsUpdateCalls.push({ tid, props });
        const { tab } = findRawTab(tid);
        if (props.url) tab.url = props.url;
        tab.status = "complete";
        return tab;
      },
      create: async (opts) => ({
        id: 999, windowId: 20, url: opts.url, title: "New", status: "complete",
      }),
      remove: async () => {},
      goBack: async () => {},
      goForward: async () => {},
    },
    scripting: {
      executeScript: async ({ target }) => {
        if (target.tabId === 203) {
          return [{
            result: {
              ok: true,
              status: "completed",
              ref: "b1",
              action: "click",
              before_url: "https://example.org/docs",
              after_url: "https://example.org/docs",
              before_title: "Docs",
              after_title: "Docs",
              dom_changed: true,
              navigation_verified: false,
            },
          }];
        }
        throw new Error("Cannot access contents of url");
      },
    },
  },
};

vm.createContext(ctx);
vm.runInContext(src, ctx);

(async () => {
  await new Promise((r) => setTimeout(r, 20));
  // 1. Token passed via Sec-WebSocket-Protocol, never in ws:// URL
  assert.strictEqual(wsInstances.length, 1);
  assert.strictEqual(wsInstances[0].url, "ws://127.0.0.1:8766");
  assert.deepStrictEqual(
    Array.from(wsInstances[0].protocols),
    ["clea-ext.v1", "clea-ext.token.tok_secret_1234567890abcdef"]
  );
  assert.ok(sentFrames.some((f) => f.method === "bridge.hello" && f.params.browser === "chrome"));

  // 2. Restricted URL detection
  assert.strictEqual(ctx.isRestrictedUrl("chrome://settings/"), true);
  assert.strictEqual(ctx.isRestrictedUrl("edge://extensions"), true);
  assert.strictEqual(ctx.isRestrictedUrl("https://chromewebstore.google.com/detail/xyz"), true);
  assert.strictEqual(ctx.isRestrictedUrl("https://www.youtube.com/"), false);

  // 3. tabs.list returns PWA (app) and normal windows
  const listed = await ctx.handleRpcMethod("tabs.list", {});
  assert.strictEqual(listed.tabs.length, 4);
  assert.strictEqual(listed.tabs[0].windowType, "app");
  assert.strictEqual(listed.tabs[0].isPwa, true);

  // 4. Restricted page raises structured rpcCode === 'restricted_page'
  let restrictedErr = null;
  try {
    await ctx.handleRpcMethod("dom.snapshot", { tabId: 202 });
  } catch (e) {
    restrictedErr = e;
  }
  assert.ok(restrictedErr && restrictedErr.rpcCode === "restricted_page");

  let storeErr = null;
  try {
    await ctx.handleRpcMethod("dom.snapshot", { tabId: 204 });
  } catch (e) {
    storeErr = e;
  }
  assert.ok(storeErr && storeErr.rpcCode === "restricted_page");

  // 5. Background dom.act on inactive tab 203 does NOT steal OS/window focus!
  windowsUpdateCalls.length = 0;
  tabsUpdateCalls.length = 0;
  const actRes = await ctx.handleRpcMethod(
    "dom.act",
    { tabId: 203, ref: "b1", action: "click", settleTimeoutMs: 80 }
  );
  assert.strictEqual(actRes.ok, true);
  assert.strictEqual(windowsUpdateCalls.length, 0);
  assert.strictEqual(tabsUpdateCalls.length, 0);

  // 6. tabs.open reuses existing matching PWA when preferPwa=true
  const opened = await ctx.handleRpcMethod("tabs.open", {
    url: "https://www.youtube.com/playlist?list=WL",
    preferPwa: true,
    settleTimeoutMs: 80,
  });
  assert.strictEqual(opened.ok, true);
  assert.strictEqual(opened.reused, true);
  assert.strictEqual(opened.tab_id, 101);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    proc = subprocess.run(
        [node_exe, "-e", harness_js, bg_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node background.js runtime harness failed:\n{proc.stderr}"


def test_extension_bridge_never_writes_to_host_localappdata(tmp_path: Path) -> None:
    """Verify tests isolate token files strictly away from host %LOCALAPPDATA%\\clea."""
    host_token = Path(os.environ.get("LOCALAPPDATA", "")) / "clea" / "extension_bridge.token"
    existed_before = host_token.exists()
    mtime_before = host_token.stat().st_mtime if existed_before else None

    bridge = ExtensionBridge(host="127.0.0.1", port=0, token_file=tmp_path / "isolated.token")
    assert bridge.token_file == tmp_path / "isolated.token"
    assert get_default_extension_bridge() is None
    set_default_extension_bridge(None)

    if existed_before:
        assert host_token.stat().st_mtime == mtime_before
    else:
        assert not host_token.exists()


# ===========================================================================
# 6. Regression Tests: JSDOM Injected Scripts, Popup UI, Real Wire & Edge Cases
# ===========================================================================


@pytest.mark.asyncio
async def test_cdp_bridge_ref_ownership_non_numeric_target_id_and_timeout_safety(
    tmp_path: Path,
) -> None:
    """Verify cross-transport ref ownership, explicit target_id isolation, and timeout safety."""
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/ref-ownership\n", encoding="utf-8")
    cdp_state = _MinimalCDPState()
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    token_path = tmp_path / "extension_bridge.token"

    async with ExtensionBridge(
        host="127.0.0.1",
        port=0,
        token_file=token_path,
        command_timeout=0.15,
    ) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=cdp_state.connector(),
            extension_bridge=ext_bridge,
        )
        try:
            # 1. Snapshot via extension (caches b1='Watch Later' & b2='Search' on tab 101)
            snap_ext = await cdp_bridge.cdp_snapshot(target_id="101")
            assert snap_ext["ok"] is True
            assert snap_ext["transport"] == "mv3_extension"

            # Explicit tab isolation: b2 exists in tab 101, NOT tab 202 or non-numeric CDP ID!
            assert ext_bridge.has_cached_ref("b2", target_id="101") is True
            assert ext_bridge.has_cached_ref("b2", target_id="202") is False
            assert ext_bridge.has_cached_ref("b1", target_id="cdp-tab-1") is False

            # Explicit nonexistent numeric tab ID returns no_active_target (never snaps wrong tab)
            missing_snap = await ext_bridge.snapshot(target_id="99999")
            assert missing_snap["ok"] is False
            assert missing_snap["status"] == "no_active_target"

            # 2. Switch to restricted tab -> CDP fallback snapshots chrome://settings/ (caches b1)
            ext_client.force_restricted_tabs.add(202)
            snap_cdp = await cdp_bridge.cdp_snapshot(target_id="202")
            assert snap_cdp["ok"] is True
            assert snap_cdp["transport"] == "cdp"
            assert snap_cdp["elements"][0]["name"] == "Privacy and security"

            # 3. Unqualified cdp_act("b1", "click") MUST act on the FRESH CDP snapshot, NOT stale
            #    extension ref b1 on tab 101!
            ext_client.received_methods.clear()
            act_cdp = await cdp_bridge.cdp_act("b1", "click")
            assert act_cdp["ok"] is True
            assert act_cdp["transport"] == "cdp"
            assert act_cdp["target_id"] == "cdp-tab-1"
            assert len(cdp_state.clicked_nodes) == 1
            assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            # 4. Explicit non-numeric CDP target_id ALWAYS routes to CDP even after fresh ext snap
            snap_ext2 = await cdp_bridge.cdp_snapshot(target_id="101")
            assert snap_ext2["transport"] == "mv3_extension"
            snap_cdp_direct = await cdp_bridge.cdp_snapshot(target_id="cdp-tab-1")
            assert snap_cdp_direct["ok"] is True
            assert snap_cdp_direct["transport"] == "cdp"

            act_cdp_direct = await cdp_bridge.cdp_act("b1", "click", target_id="cdp-tab-1")
            assert act_cdp_direct["ok"] is True
            assert act_cdp_direct["transport"] == "cdp"
            assert act_cdp_direct["target_id"] == "cdp-tab-1"

            # 5. Extension timeouts NEVER crash read-only or mutating CDPBridge operations!
            #    - While the MV3 extension is still connected, read-only ops stay on
            #      mv3_extension and return structured timeout (never probing/attaching CDP).
            ext_client.hang_methods.update({"tabs.list", "dom.snapshot", "dom.read_text"})
            listed = await cdp_bridge.list_tabs()
            assert listed["ok"] is False
            assert listed["status"] == "timeout"
            assert listed["transport"] == "mv3_extension"

            snap_timeout = await cdp_bridge.cdp_snapshot()
            assert snap_timeout["ok"] is False
            assert snap_timeout["status"] == "timeout"
            assert snap_timeout["transport"] == "mv3_extension"

            state_timeout = await cdp_bridge.cdp_get_active_page_state()
            assert state_timeout["ok"] is False
            assert state_timeout["status"] == "timeout"
            assert state_timeout["transport"] == "mv3_extension"

            text_timeout = await cdp_bridge.read_page_text()
            assert text_timeout["ok"] is False
            assert text_timeout["status"] == "timeout"
            assert text_timeout["transport"] == "mv3_extension"

            # Mutating ops return structured timeout with goal_verified=False (no double-mutate)
            ext_client.hang_methods.update({"tabs.navigate", "tabs.open"})
            cdp_state.navigated_urls.clear()
            nav_to = await cdp_bridge.cdp_navigate(
                "https://example.org/no-double-nav", settle_timeout_s=0.1
            )
            assert nav_to["ok"] is False
            assert nav_to["status"] == "timeout"
            assert nav_to["transport"] == "mv3_extension"
            assert nav_to["goal_verified"] is False
            assert cdp_state.navigated_urls == []

            open_to = await cdp_bridge.open_or_focus_url(
                "https://example.org/no-double-open", settle_timeout_s=0.1
            )
            assert open_to["ok"] is False
            assert open_to["status"] == "timeout"
            assert open_to["goal_verified"] is False
            assert cdp_state.navigated_urls == []

            # 6. Cancelled in-flight call cleans up _pending (zero leaked futures)
            call_task = asyncio.create_task(ext_bridge.call("tabs.list", timeout=5.0))
            await asyncio.sleep(0.03)
            call_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call_task
            assert len(ext_bridge._pending) == 0

            # 7. Superseding connection clears old ref cache (no stale refs across browsers)
            ext_client.hang_methods.clear()
            ext2 = FakeMV3ExtensionClient(browser="edge", version="0.2.0")
            await ext2.connect(ext_bridge.bound_port, ext_bridge.token)
            try:
                assert ext_bridge.browser_name == "edge"
                assert ext_bridge.has_cached_ref("b1") is False
            finally:
                await ext2.disconnect()

            # 8. After disconnect + unavailable CDP, last_transport resets to "cdp"
            await ext_client.disconnect()
            cdp_no_debug = CDPBridge(
                devtools_port_path=tmp_path / "missing_port",
                env={},
                legacy_version_url="",
                extension_bridge=ext_bridge,
            )
            cdp_no_debug._last_transport = "mv3_extension"
            unavail = await cdp_no_debug.cdp_snapshot()
            assert unavail["ok"] is False
            assert unavail["cdp_available"] is False
            assert unavail["transport"] == "cdp"
            assert cdp_no_debug.last_transport == "cdp"
            await cdp_no_debug.aclose()
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


def test_daemon_resolve_browser_transport_no_singleton_side_effect_and_empty_port_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_resolve_browser_transport must not lazily install a default CDPBridge singleton."""
    set_default_cdp_bridge(None)
    assert has_explicit_default_cdp_bridge() is False

    # Empty CLEA_EXT_BRIDGE_PORT="" with daemon port=0 must stay ephemeral (0), not bind 8766
    monkeypatch.setenv("CLEA_EXT_BRIDGE_PORT", "")
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_StubProvider(), registry=registry, memory=memory)
    daemon = CleaDaemon(agent=agent, host="127.0.0.1", port=0)
    assert daemon.extension_bridge is not None
    assert daemon.extension_bridge.port == 0

    transport = daemon._resolve_browser_transport(
        {"ok": False, "status": "cdp_unavailable", "source": "cdp", "cdp_available": False}
    )
    assert transport == "cdp"
    assert has_explicit_default_cdp_bridge() is False


def test_mv3_injected_dom_functions_and_popup_ui_in_real_jsdom() -> None:
    """Execute real domSnapshotInPage, domActInPage, domReadTextInPage, and popup UI in JSDOM."""
    node_exe = shutil.which("node")
    assert node_exe is not None
    jsdom_dir = REPO_ROOT / "ui" / "node_modules" / "jsdom"
    if not jsdom_dir.exists():
        pytest.skip("jsdom not available in ui/node_modules")

    harness_js = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");
const { JSDOM } = require(process.argv[2]);

const extDir = process.argv[1];
const bgSrc = fs.readFileSync(path.join(extDir, "background.js"), "utf8");
const popupHtml = fs.readFileSync(path.join(extDir, "popup.html"), "utf8");
const popupJs = fs.readFileSync(path.join(extDir, "popup.js"), "utf8");

// Extract injected page functions from real background.js
const bgCtx = {
  console, URL, setTimeout, clearTimeout, setInterval: () => 1, clearInterval: () => {},
  navigator: { userAgent: "Chrome/158.0" },
  WebSocket: class { static OPEN = 1; constructor() {} close() {} },
  chrome: {
    storage: { local: { get: async () => ({}), set: async () => {}, remove: async () => {} } },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
  },
};
vm.createContext(bgCtx);
vm.runInContext(bgSrc, bgCtx);

const dom = new JSDOM(`<!doctype html><html><head><title>App Page</title></head><body>
  <main>
    <h1>Dashboard</h1>
    <button id="dead-btn">Dead Button</button>
    <button id="toggle-btn">Play</button>
    <button id="async-btn">Async Toggle</button>
    <input id="search" type="search" placeholder="Search music" value="" />
    <input id="pwd" type="password" aria-label="Secret Password" value="my-secret" />
    <select id="sel" aria-label="Theme">
      <option value="light">Light</option>
      <option value="dark">Dark</option>
    </select>
    <div id="hidden" style="display:none"><button id="hidden-btn">Hidden</button></div>
    <div id="shadow-host"></div>
    <script>const ignored = "DO_NOT_READ_SCRIPT";</script>
  </main>
</body></html>`, { url: "https://app.example.com/home", runScripts: "dangerously" });

const win = dom.window;
const doc = win.document;

win.Element.prototype.getBoundingClientRect = function() {
  if (this.closest && this.closest("[style*=none]")) {
    return { x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 };
  }
  return { x: 12, y: 24, width: 120, height: 32, top: 24, left: 12, right: 132, bottom: 56 };
};

// Open Shadow DOM with aria-labelledby AND label[for] AND sibling button
const shadow = doc.getElementById("shadow-host").attachShadow({ mode: "open" });
shadow.innerHTML = `
  <span id="s-lbl">Shadow Search</span>
  <input id="s-in" aria-labelledby="s-lbl" type="text" />
  <label for="s-in2">Shadow Filter</label>
  <input id="s-in2" type="text" />
  <button id="s-btn">Shadow Go</button>
`;

const toggleBtn = doc.getElementById("toggle-btn");
toggleBtn.addEventListener("click", () => {
  toggleBtn.textContent = toggleBtn.textContent === "Play" ? "Stop" : "Play";
});

const asyncBtn = doc.getElementById("async-btn");
asyncBtn.addEventListener("click", () => {
  Promise.resolve().then(() => {
    asyncBtn.setAttribute("data-state", "active");
  });
});

const snapFn = win.eval("(" + bgCtx.domSnapshotInPage.toString() + ")");
const actFn = win.eval("(" + bgCtx.domActInPage.toString() + ")");
const readFn = win.eval("(" + bgCtx.domReadTextInPage.toString() + ")");

(async () => {
  const snap = snapFn({ maxElements: 60, interactiveOnly: false });
  assert.strictEqual(snap.url, "https://app.example.com/home");
  assert.ok(
    !snap.elements.some((e) => e.name === "Hidden"),
    "display:none subtree must be skipped"
  );

  // 1. Shadow DOM aria-labelledby & label[for] accessible names resolve properly
  const shadowSearch = snap.elements.find((e) => e.name === "Shadow Search");
  const shadowFilter = snap.elements.find((e) => e.name === "Shadow Filter");
  assert.ok(shadowSearch && shadowSearch.role === "textbox", "Shadow aria-labelledby failed");
  assert.ok(shadowFilter && shadowFilter.role === "textbox", "Shadow label[for] failed");

  // 2. Password value is NEVER leaked in snapshots
  const pwdEl = snap.elements.find((e) => e.name === "Secret Password");
  assert.ok(pwdEl && pwdEl.value === null);

  // 3. Dead no-op button click MUST report dom_changed=false (no el.focus() false positive)
  const deadEl = snap.elements.find((e) => e.name === "Dead Button");
  const deadRes = await actFn({ ref: deadEl.ref, action: "click" });
  assert.strictEqual(deadRes.ok, true);
  assert.strictEqual(deadRes.dom_changed, false, "Dead button click reported dom_changed=true!");

  // 4. Equal-length toggle ("Play"->"Stop") on focused button MUST report dom_changed=true
  toggleBtn.focus();
  const toggleEl = snap.elements.find((e) => e.name === "Play");
  const toggleRes = await actFn({ ref: toggleEl.ref, action: "click" });
  assert.strictEqual(toggleRes.ok, true);
  assert.strictEqual(toggleBtn.textContent, "Stop");
  assert.strictEqual(toggleRes.dom_changed, true, "Equal-length toggle missed DOM mutation!");

  // 5. Microtask-queued DOM attribute update MUST report dom_changed=true
  const asyncEl = snap.elements.find((e) => e.name === "Async Toggle");
  const asyncRes = await actFn({ ref: asyncEl.ref, action: "click" });
  assert.strictEqual(asyncRes.ok, true);
  assert.strictEqual(asyncBtn.getAttribute("data-state"), "active");
  assert.strictEqual(asyncRes.dom_changed, true, "Microtask DOM mutation was missed!");

  // 6. Focus switching between siblings inside the SAME ShadowRoot MUST report dom_changed=true
  shadow.getElementById("s-in").focus();
  const shadowBtn = snap.elements.find((e) => e.name === "Shadow Go");
  const focusRes = await actFn({ ref: shadowBtn.ref, action: "focus" });
  assert.strictEqual(focusRes.ok, true);
  assert.strictEqual(focusRes.dom_changed, true, "Shadow DOM sibling focus missed!");

  // 7. set_value & type fire input+change events; set_value on <button> returns not_editable
  const searchEl = snap.elements.find((e) => e.role === "searchbox");
  const inputLog = [];
  let changeCount = 0;
  doc.getElementById("search").addEventListener("input", (ev) => inputLog.push(ev.data));
  doc.getElementById("search").addEventListener("change", () => changeCount++);

  const setRes = await actFn({ ref: searchEl.ref, action: "set_value", text: "lofi" });
  assert.strictEqual(setRes.ok, true);
  assert.strictEqual(setRes.value, "lofi");
  assert.strictEqual(setRes.dom_changed, true);

  const typeRes = await actFn({ ref: searchEl.ref, action: "type", text: " beats" });
  assert.strictEqual(typeRes.ok, true);
  assert.strictEqual(typeRes.value, "lofi beats");
  assert.strictEqual(inputLog[inputLog.length - 1], " beats");
  assert.strictEqual(changeCount, 2);

  const badSet = await actFn({ ref: deadEl.ref, action: "set_value", text: "oops" });
  assert.strictEqual(badSet.ok, false);
  assert.strictEqual(badSet.status, "not_editable");

  // 8. press parses modifier chords (Ctrl+a) and digit keys (Digit1)
  const keyEvents = [];
  doc.getElementById("search").addEventListener("keydown", (ev) => {
    keyEvents.push({ key: ev.key, code: ev.code, ctrlKey: ev.ctrlKey, shiftKey: ev.shiftKey });
  });
  await actFn({ ref: searchEl.ref, action: "press", key: "Ctrl+a" });
  await actFn({ ref: searchEl.ref, action: "press", key: "1" });
  assert.deepStrictEqual(
    keyEvents[0],
    { key: "a", code: "KeyA", ctrlKey: true, shiftKey: false }
  );
  assert.deepStrictEqual(
    keyEvents[1],
    { key: "1", code: "Digit1", ctrlKey: false, shiftKey: false }
  );

  // 9. select chooses option by label
  const selEl = snap.elements.find((e) => e.tag === "select");
  const selRes = await actFn({ ref: selEl.ref, action: "select", value: "Dark" });
  assert.strictEqual(selRes.ok, true);
  assert.strictEqual(selRes.value, "dark");

  // 10. Truncated re-snapshot MUST clear ALL stale data-clea-ref markers inside Shadow DOM
  const snapSmall = snapFn({ maxElements: 2 });
  assert.strictEqual(snapSmall.elements.length, 2);
  assert.strictEqual(shadow.querySelectorAll("[data-clea-ref]").length, 0);

  // 11. domReadTextInPage extracts visible text without <script> content
  const readRes = readFn(500);
  assert.strictEqual(readRes.ok, true);
  assert.ok(readRes.text.includes("Dashboard"));
  assert.ok(!readRes.text.includes("DO_NOT_READ_SCRIPT"));

  // 12. Popup UI interactive verification in JSDOM
  const pDom = new JSDOM(popupHtml, { runScripts: "dangerously" });
  const pWin = pDom.window;
  const sent = [];
  pWin.chrome = {
    runtime: {
      lastError: null,
      sendMessage: (msg, cb) => {
        sent.push(msg);
        if (msg.type === "clea.getStatus") {
          cb({
            ok: true, status: "unconfigured", port: 8766, hasToken: false,
            lastError: "Token needed",
          });
        } else if (msg.type === "clea.saveConfig") {
          if (msg.token === "bad tok!") {
            cb({
              ok: false, status: "unconfigured", port: 8766, hasToken: false,
              lastError: "Invalid token",
            });
          } else {
            cb({ ok: true, status: "connecting", port: msg.port, hasToken: true });
          }
        } else if (msg.type === "clea.reconnect") {
          cb({ ok: true, status: "connected", port: 8766, hasToken: true, browser: "chrome" });
        }
      },
    },
  };
  pWin.eval(popupJs);
  const pDoc = pWin.document;
  assert.strictEqual(pDoc.getElementById("status-pill").textContent, "Token Needed");
  pDoc.getElementById("token-input").value = "bad tok!";
  pDoc.getElementById("save-btn").click();
  assert.strictEqual(
    pDoc.getElementById("token-input").value,
    "bad tok!",
    "Invalid token should remain editable"
  );
  pDoc.getElementById("token-input").value = "valid_token_1234567890";
  pDoc.getElementById("save-btn").click();
  assert.strictEqual(pDoc.getElementById("token-input").value, "");
  assert.strictEqual(pDoc.getElementById("status-pill").textContent, "Connecting");
  pDoc.getElementById("reconnect-btn").click();
  assert.strictEqual(pDoc.getElementById("status-pill").textContent, "Connected");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    proc = subprocess.run(
        [node_exe, "-e", harness_js, str(EXTENSION_DIR), str(jsdom_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JSDOM extension verification failed:\n{proc.stderr}"


@pytest.mark.asyncio
async def test_real_background_js_connects_over_loopback_ws_to_python_extension_bridge(
    tmp_path: Path,
) -> None:
    """True end-to-end wire test: real extension/background.js talking to real ExtensionBridge."""
    node_exe = shutil.which("node")
    assert node_exe is not None
    jsdom_dir = REPO_ROOT / "ui" / "node_modules" / "jsdom"
    if not jsdom_dir.exists():
        pytest.skip("jsdom not available in ui/node_modules")

    token_path = tmp_path / "extension_bridge.token"
    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as bridge:
        worker_js = r"""
const fs = require("fs");
const vm = require("vm");
const { JSDOM } = require(process.argv[2]);

const bgSrc = fs.readFileSync(process.argv[1], "utf8");
const bridgePort = Number(process.argv[3]);
const bridgeToken = process.argv[4];

// Build a live JSDOM backing tab 101 so chrome.scripting.executeScript runs REAL injected code!
const dom = new JSDOM(`<!doctype html><html><head><title>Live Wire Tab</title></head><body>
  <main>
    <button id="btn">Play</button>
    <input id="q" type="search" placeholder="Search" />
  </main>
</body></html>`, { url: "https://app.example.com/#/inbox", runScripts: "dangerously" });
dom.window.Element.prototype.getBoundingClientRect = () => ({
  x: 10, y: 10, width: 100, height: 30, top: 10, left: 10, right: 110, bottom: 40,
});
const btn = dom.window.document.getElementById("btn");
btn.addEventListener("click", () => {
  btn.textContent = btn.textContent === "Play" ? "Stop" : "Play";
});

const mockWindows = [
  {
    id: 1,
    type: "normal",
    state: "normal",
    focused: true,
    tabs: [
      {
        id: 101, windowId: 1, title: "Live Wire Tab",
        url: "https://app.example.com/#/inbox",
        active: true, audible: false, index: 0, incognito: false, status: "complete",
      },
    ],
  },
];

let stored = { bridgeToken, bridgePort };
let msgListener = null;

const ctx = {
  console,
  URL,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  navigator: { userAgent: "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36" },
  WebSocket: globalThis.WebSocket,
  chrome: {
    storage: {
      local: {
        get: async () => ({ ...stored }),
        set: async (u) => { stored = { ...stored, ...u }; },
        remove: async (keys) => { for (const k of keys) delete stored[k]; },
      },
    },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: (fn) => { msgListener = fn; } },
    },
    windows: {
      getAll: async () => mockWindows,
      get: async (wid) => mockWindows.find((w) => w.id === wid),
      update: async () => {},
    },
    tabs: {
      get: async (tid) => {
        for (const w of mockWindows) {
          for (const t of w.tabs) if (t.id === tid) return t;
        }
        throw new Error(`No tab with id: ${tid}`);
      },
      update: async (tid, props) => {
        const t = mockWindows[0].tabs.find((x) => x.id === tid);
        if (props.url) t.url = props.url;
        t.status = "complete";
        return t;
      },
      create: async (opts) => {
        const created = {
          id: 505, windowId: 1,
          // Simulate a tab stuck on about:blank when opening blank.invalid
          url: opts.url.includes("stuck-blank") ? "about:blank" : opts.url,
          title: opts.url.includes("stuck-blank") ? "" : "Loaded Page",
          active: true, status: "complete",
        };
        mockWindows[0].tabs.push(created);
        return created;
      },
      remove: async () => {},
      goBack: async () => {},
      goForward: async () => {},
    },
    scripting: {
      executeScript: async ({ func, args }) => {
        const fn = dom.window.eval("(" + func.toString() + ")");
        const res = await fn(...(args || []));
        return [{ result: res }];
      },
    },
  },
};

vm.createContext(ctx);
vm.runInContext(bgSrc, ctx);

// Trigger an extension-initiated keepalive ping shortly after connect to verify real pong handling
setTimeout(() => {
  ctx.sendKeepalivePing();
}, 150);

// Print status on stdin newline so parent can verify ping/pong & clean shutdown
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  if (chunk.includes("STATUS")) {
    const st = vm.runInContext(
      "({ status: state.status, pendingPingId: state.pendingPingId,"
      + " lastPongAt: state.lastPongAt, pingSeq: state.pingSeq })",
      ctx
    );
    process.stdout.write(JSON.stringify(st) + "\n");
  }
  if (chunk.includes("QUIT")) {
    ctx.closeActiveSocket();
    process.exit(0);
  }
});
"""
        proc = await asyncio.create_subprocess_exec(
            node_exe,
            "-e",
            worker_js,
            str(EXTENSION_DIR / "background.js"),
            str(jsdom_dir),
            str(bridge.bound_port),
            bridge.token,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            # Wait for real background.js to complete WebSocket handshake & bridge.hello
            # (allow generous budget for cold JSDOM require on Windows NTFS junctions)
            for _ in range(400):
                if bridge.is_connected and bridge.browser_name == "chrome":
                    break
                if proc.returncode is not None:
                    break
                await asyncio.sleep(0.05)
            if not bridge.is_connected:
                stderr_bytes = b""
                if proc.stderr is not None and proc.returncode is not None:
                    stderr_bytes = await proc.stderr.read()
                err_txt = stderr_bytes.decode("utf-8", errors="replace")
                pytest.fail(
                    f"Real background.js failed to connect to bridge "
                    f"(returncode={proc.returncode}, stderr={err_txt!r})"
                )
            assert bridge.browser_name == "chrome"

            # 1. Real tabs.list over wire
            tabs = await bridge.list_tabs()
            assert len(tabs) == 1 and tabs[0].id == 101

            # 2. Real dom.snapshot -> real domSnapshotInPage in JSDOM
            snap = await bridge.snapshot(target_id="101")
            assert snap["ok"] is True
            assert [el["name"] for el in snap["elements"]] == ["Play", "Search"]

            # 3. Real dom.act -> real domActInPage (equal-length Play -> Stop toggle)
            act_toggle = await bridge.act("b1", "click")
            assert act_toggle["ok"] is True
            assert act_toggle["dom_changed"] is True
            assert act_toggle["goal_verified"] is True

            # 4. Real dom.read_text -> real domReadTextInPage
            txt = await bridge.read_text(target_id="101")
            assert txt["ok"] is True
            assert "Stop" in txt["text"]

            # 5. Hash-routed SPA navigation (#/inbox -> #/settings) MUST navigate (not skip!)
            hash_nav = await bridge.open_or_focus_url(
                "https://app.example.com/#/settings", settle_timeout_s=0.15
            )
            assert hash_nav["ok"] is True
            assert hash_nav["reused"] is True
            assert hash_nav["status"] == "navigated"
            assert hash_nav["after_url"] == "https://app.example.com/#/settings"
            assert hash_nav["goal_verified"] is True

            # 6. Unverified navigation stuck on about:blank MUST report goal_verified=False!
            stuck = await bridge.open_or_focus_url(
                "https://stuck-blank.unverified-site.invalid/page", settle_timeout_s=0.15
            )
            assert stuck["ok"] is True
            assert stuck["navigation_verified"] is False
            assert stuck["goal_verified"] is False

            # 7. Verify extension-initiated bridge.ping received real pong from Python bridge!
            await asyncio.sleep(0.25)
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(b"STATUS\n")
            await proc.stdin.drain()
            raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=3.0)
            ext_status = json.loads(raw_line.decode("utf-8"))
            assert ext_status["status"] == "connected"
            assert ext_status["pingSeq"] >= 1
            assert ext_status["pendingPingId"] is None, "bridge.ping never received a pong!"
            assert ext_status["lastPongAt"] is not None

            proc.stdin.write(b"QUIT\n")
            await proc.stdin.drain()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


# ===========================================================================
# 7. Round 2 Hardening Regression Tests
# ===========================================================================


@pytest.mark.asyncio
async def test_cdp_bridge_cross_transport_stale_ref_isolation_and_extra_actions(
    tmp_path: Path,
) -> None:
    """Unqualified cdp_act never bleeds stale refs or bypasses ownership via extra actions."""
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/cross-transport-stale\n", encoding="utf-8")
    cdp_state = _MinimalCDPState()
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    token_path = tmp_path / "extension_bridge.token"

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=cdp_state.connector(),
            extension_bridge=ext_bridge,
        )
        try:
            # 1. Extension snapshot on tab 101 caches b1..b3
            snap_ext = await cdp_bridge.cdp_snapshot(target_id="101")
            assert snap_ext["ok"] is True
            assert snap_ext["transport"] == "mv3_extension"
            assert [el["ref"] for el in snap_ext["elements"]] == ["b1", "b2", "b3"]

            # 2. CDP fallback snapshot caches ONLY b1 on cdp-tab-1
            ext_client.force_restricted_tabs.add(202)
            snap_cdp = await cdp_bridge.cdp_snapshot(target_id="202")
            assert snap_cdp["ok"] is True
            assert snap_cdp["transport"] == "cdp"
            assert [el["ref"] for el in snap_cdp["elements"]] == ["b1"]

            # 3. Unqualified cdp_act("b2", "click") MUST return stale_ref (NOT hit stale ext b2!)
            ext_client.received_methods.clear()
            cdp_state.clicked_nodes.clear()
            stale_click = await cdp_bridge.cdp_act("b2", "click")
            assert stale_click["ok"] is False
            assert stale_click["status"] == "stale_ref"
            assert stale_click["stale_ref"] is True
            assert stale_click["transport"] == "cdp"
            assert cdp_state.clicked_nodes == []
            assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            # 4. ext_extra_actions (scroll/focus/select) MUST NOT bypass CDP ownership
            for extra_action, kw in (
                ("scroll", {"delta_y": 200}),
                ("focus", {}),
                ("select", {"value": "Dark"}),
            ):
                with pytest.raises(ValueError, match="Unsupported CDP action"):
                    await cdp_bridge.cdp_act("b1", extra_action, **kw)
                assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            with pytest.raises(ValueError, match="Unsupported CDP action"):
                await cdp_bridge.cdp_act("b2", "scroll", delta_y=200)
            assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            # Explicit numeric target_id="101" still routes scroll to extension tab 101
            explicit_scroll = await cdp_bridge.cdp_act("b1", "scroll", delta_y=200, target_id="101")
            assert explicit_scroll["ok"] is True
            assert explicit_scroll["transport"] == "mv3_extension"

            # 5. Symmetric case: CDP snapshot has b1..b2, then Extension snapshot has ONLY b1
            cdp_state.targets["cdp-tab-1"]["ax_nodes"].append(
                {
                    "nodeId": "2",
                    "ignored": False,
                    "role": {"value": "button"},
                    "name": {"value": "Reset Settings"},
                    "backendDOMNodeId": 502,
                    "properties": [],
                }
            )
            snap_cdp2 = await cdp_bridge.cdp_snapshot(target_id="cdp-tab-1")
            assert snap_cdp2["ok"] is True
            assert snap_cdp2["transport"] == "cdp"
            assert [el["ref"] for el in snap_cdp2["elements"]] == ["b1", "b2"]

            # Tab 202 has ONLY b1 ("Play All"); snapshot it via extension
            ext_client.force_restricted_tabs.discard(202)
            snap_ext2 = await cdp_bridge.cdp_snapshot(target_id="202")
            assert snap_ext2["ok"] is True
            assert snap_ext2["transport"] == "mv3_extension"
            assert [el["ref"] for el in snap_ext2["elements"]] == ["b1"]

            # Unqualified cdp_act("b2", "click") MUST return stale_ref, NEVER hit CDP's stale b2
            # and NEVER bleed into older extension tab 101's b2!
            ext_client.received_methods.clear()
            cdp_state.clicked_nodes.clear()
            sym_stale = await cdp_bridge.cdp_act("b2", "click")
            assert sym_stale["ok"] is False
            assert sym_stale["status"] == "stale_ref"
            assert sym_stale["stale_ref"] is True
            assert sym_stale["transport"] == "mv3_extension"
            assert sym_stale["goal_verified"] is False
            assert cdp_state.clicked_nodes == []
            assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            # Unqualified cdp_act("b1", "click") still acts on fresh extension tab 202
            fresh_ext_act = await cdp_bridge.cdp_act("b1", "click")
            assert fresh_ext_act["ok"] is True
            assert fresh_ext_act["transport"] == "mv3_extension"
            assert fresh_ext_act["tab_id"] == 202

            # Explicit CDP target_id="cdp-tab-1" still executes b2 on CDP
            explicit_cdp_act = await cdp_bridge.cdp_act("b2", "click", target_id="cdp-tab-1")
            assert explicit_cdp_act["ok"] is True
            assert explicit_cdp_act["transport"] == "cdp"
            assert explicit_cdp_act["target_id"] == "cdp-tab-1"
            assert len(cdp_state.clicked_nodes) == 1

            # 6. Direct ext_bridge.snapshot() after a CDP snapshot also transfers ownership
            #    so unqualified cdp_act("b2", "click") returns stale_ref instead of hitting CDP b2
            snap_cdp3 = await cdp_bridge.cdp_snapshot(target_id="cdp-tab-1")
            assert snap_cdp3["ok"] is True
            assert [el["ref"] for el in snap_cdp3["elements"]] == ["b1", "b2"]
            # Whitespace target_id behaves as unqualified (never bypasses cdp_owns_latest)
            ext_client.received_methods.clear()
            with pytest.raises(ValueError, match="Unsupported CDP action"):
                await cdp_bridge.cdp_act("b1", "scroll", delta_y=100, target_id="   ")
            assert not any(m == "dom.act" for m, _ in ext_client.received_methods)

            direct_ext_snap = await ext_bridge.snapshot(target_id="202")
            assert direct_ext_snap["ok"] is True
            assert [el["ref"] for el in direct_ext_snap["elements"]] == ["b1"]
            cdp_state.clicked_nodes.clear()
            direct_stale = await cdp_bridge.cdp_act("b2", "click")
            assert direct_stale["ok"] is False
            assert direct_stale["status"] == "stale_ref"
            assert direct_stale["transport"] == "mv3_extension"
            assert cdp_state.clicked_nodes == []

            # 7. If extension disconnects after owning latest snapshot, unqualified cdp_act
            #    returns stale_ref rather than falling back to an older CDP snapshot
            snap_ext3 = await cdp_bridge.cdp_snapshot(target_id="202")
            assert snap_ext3["ok"] is True
            cdp_state.clicked_nodes.clear()
            await ext_client.disconnect()
            disconnected_stale = await cdp_bridge.cdp_act("b1", "click")
            assert disconnected_stale["ok"] is False
            assert disconnected_stale["status"] == "stale_ref"
            assert cdp_state.clicked_nodes == []
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


def test_strict_domain_url_matching_in_python_and_background_js(tmp_path: Path) -> None:
    """Full URLs/domains never match sibling TLDs or brand-mentioning titles in Python or JS."""
    bridge = ExtensionBridge(host="127.0.0.1", port=0, token_file=tmp_path / "tok")
    tabs = [
        ExtensionTabInfo(
            id=1,
            window_id=10,
            window_type="app",
            title="Example Org Docs",
            url="https://example.org/docs",
            active=True,
            focused=True,
        ),
        ExtensionTabInfo(
            id=2,
            window_id=11,
            window_type="app",
            title="Google launches new AI model | Hacker News",
            url="https://news.ycombinator.com/item?id=12345",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=3,
            window_id=12,
            window_type="app",
            title="Claude",
            url="https://claude.ai/",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=4,
            window_id=13,
            window_type="app",
            title="YouTube",
            url="https://www.youtube.com/",
            active=True,
            focused=False,
        ),
    ]

    # Full URL / TLD domain MUST NOT match sibling TLD or title substring
    assert bridge.select_tab(tabs, "https://example.com/start", prefer_pwa=True) is None
    assert bridge.select_tab(tabs, "example.com", prefer_pwa=True) is None
    assert bridge.select_tab(tabs, "https://www.google.com/search?q=clea", prefer_pwa=True) is None
    assert bridge.select_tab(tabs, "google.com", prefer_pwa=True) is None
    # Subdomain prefix stripping must never strip 'open.ai' down to TLD 'ai' and match 'claude.ai'
    assert bridge.select_tab(tabs, "https://open.ai/", prefer_pwa=True) is None

    # Exact/subdomain host match works (one-way: apex query matches subdomain tab,
    # while specific subdomain query NEVER hijacks/closes apex tab)
    tabs_with_sub = [
        *tabs,
        ExtensionTabInfo(
            id=5,
            window_id=14,
            window_type="app",
            title="Example Portal",
            url="https://docs.example.com/guide",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=6,
            window_id=15,
            window_type="app",
            title="Google",
            url="https://google.com/",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=7,
            window_id=16,
            window_type="app",
            title="BBC News",
            url="https://bbc.co.uk/news",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=8,
            window_id=17,
            window_type="app",
            title="Clea UI",
            url="http://localhost:5173/ui",
            active=True,
            focused=False,
        ),
        ExtensionTabInfo(
            id=9,
            window_id=18,
            window_type="app",
            title="Running localhost securely",
            url="https://blog.example.net/post",
            active=True,
            focused=False,
        ),
    ]
    matched_sub = bridge.select_tab(tabs_with_sub, "https://example.com/start", prefer_pwa=True)
    assert matched_sub is not None and matched_sub.id == 5
    # Subdomain query must NEVER hijack apex google.com
    assert bridge.select_tab(tabs_with_sub, "https://mail.google.com/", prefer_pwa=True) is None
    assert bridge.select_tab(tabs_with_sub, "mail.google.com", prefer_pwa=True) is None
    # 2-part public suffix protection: open.co.uk must NEVER strip to co.uk and match bbc.co.uk
    assert bridge.select_tab(tabs_with_sub, "https://open.co.uk/", prefer_pwa=True) is None
    assert bridge.select_tab(tabs_with_sub, "open.co.uk", prefer_pwa=True) is None
    # Port isolation: localhost:3000 must NEVER match localhost:5173
    assert bridge.select_tab(tabs_with_sub, "http://localhost:3000/", prefer_pwa=True) is None
    assert bridge.select_tab(tabs_with_sub, "localhost:3000", prefer_pwa=True) is None
    matched_port = bridge.select_tab(tabs_with_sub, "http://localhost:5173/chat", prefer_pwa=True)
    assert matched_port is not None and matched_port.id == 8
    # Bare 'localhost' is a domain hint and must NEVER match title substring on unrelated host
    assert bridge.select_tab([tabs_with_sub[-1]], "localhost", prefer_pwa=True) is None
    # Default port normalization: https://google.com:443/ matches https://google.com/
    matched_default_port = bridge.select_tab(
        tabs_with_sub, "https://google.com:443/", prefer_pwa=True
    )
    assert matched_default_port is not None and matched_default_port.id == 6

    # Bare non-domain brand token still matches
    matched_brand = bridge.select_tab(tabs, "youtube", prefer_pwa=True)
    assert matched_brand is not None and matched_brand.id == 4

    # Exact URL beats same-origin focused tab
    same_origin_tabs = [
        ExtensionTabInfo(
            id=10,
            window_id=20,
            window_type="normal",
            title="Home",
            url="https://example.com/",
            active=True,
            focused=True,
        ),
        ExtensionTabInfo(
            id=11,
            window_id=20,
            window_type="normal",
            title="Home",
            url="https://example.com/settings",
            active=False,
            focused=False,
        ),
    ]
    exact = bridge.select_tab(same_origin_tabs, "https://example.com/settings", prefer_pwa=False)
    assert exact is not None and exact.id == 11

    # Verify identical behavior in real extension/background.js (tabs.open/focus/close)
    node_exe = shutil.which("node")
    assert node_exe is not None
    bg_path = str(EXTENSION_DIR / "background.js")

    harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const removedTabs = [];
const createdTabs = [];
let nextId = 800;

const mockWindows = [
  {
    id: 1,
    type: "normal",
    state: "normal",
    focused: true,
    tabs: [
      {
        id: 301, windowId: 1, title: "Example Org Docs",
        url: "https://example.org/docs", active: true, status: "complete",
      },
      {
        id: 302, windowId: 1,
        title: "Google launches new AI model | Hacker News",
        url: "https://news.ycombinator.com/item?id=1",
        active: false, status: "complete",
      },
      {
        id: 303, windowId: 1, title: "Claude",
        url: "https://claude.ai/", active: false, status: "complete",
      },
      {
        id: 304, windowId: 1, title: "YouTube",
        url: "https://www.youtube.com/", active: false, status: "complete",
      },
    ],
  },
];

function findTab(tid) {
  for (const w of mockWindows) {
    for (const t of w.tabs) if (t.id === tid) return { tab: t, win: w };
  }
  throw new Error(`No tab ${tid}`);
}

const ctx = {
  console, URL, setTimeout, clearTimeout, setInterval: () => 1, clearInterval: () => {},
  navigator: { userAgent: "Chrome/158.0" },
  WebSocket: class { static OPEN = 1; constructor() {} close() {} },
  chrome: {
    storage: { local: { get: async () => ({}), set: async () => {}, remove: async () => {} } },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
    windows: {
      getAll: async () => mockWindows,
      get: async (wid) => mockWindows.find((w) => w.id === wid),
      update: async () => {},
    },
    tabs: {
      get: async (tid) => findTab(tid).tab,
      update: async (tid, props) => {
        const { tab } = findTab(tid);
        if (props.url) tab.url = props.url;
        tab.status = "complete";
        return tab;
      },
      create: async (opts) => {
        nextId += 1;
        const t = {
          id: nextId, windowId: 1, title: "Created",
          url: opts.url, active: true, status: "complete",
        };
        createdTabs.push(t);
        mockWindows[0].tabs.push(t);
        return t;
      },
      remove: async (tid) => { removedTabs.push(tid); },
    },
  },
};
vm.createContext(ctx);
vm.runInContext(src, ctx);

(async () => {
  // 1. tabs.focus MUST NOT match sibling TLD, brand-in-title, or stripped TLD
  const rpc = (m, p) => ctx.handleRpcMethod(m, p);
  assert.strictEqual((await rpc("tabs.focus", { url: "https://example.com/page" })).ok, false);
  assert.strictEqual((await rpc("tabs.focus", { domain: "example.com" })).ok, false);
  assert.strictEqual((await rpc("tabs.focus", { url: "https://www.google.com/" })).ok, false);
  assert.strictEqual((await rpc("tabs.focus", { domain: "google.com" })).ok, false);
  assert.strictEqual((await rpc("tabs.focus", { url: "https://open.ai/" })).ok, false);

  // 2. tabs.close MUST NOT close example.org or Hacker News tab
  assert.strictEqual((await rpc("tabs.close", { url: "https://example.com/page" })).ok, false);
  assert.strictEqual((await rpc("tabs.close", { domain: "google.com" })).ok, false);
  assert.strictEqual(removedTabs.length, 0);

  // 3. tabs.open MUST open new tabs instead of hijacking example.org or Hacker News
  const openEx = await rpc("tabs.open", {
    url: "https://example.com/page",
    settleTimeoutMs: 80,
  });
  assert.strictEqual(openEx.ok, true);
  assert.strictEqual(openEx.reused, false);
  assert.notStrictEqual(openEx.tab_id, 301);

  const openG = await rpc("tabs.open", {
    url: "https://www.google.com/search?q=clea",
    settleTimeoutMs: 80,
  });
  assert.strictEqual(openG.ok, true);
  assert.strictEqual(openG.reused, false);
  assert.notStrictEqual(openG.tab_id, 302);
  assert.strictEqual(createdTabs.length, 2);

  // 4. One-way subdomain safety, port isolation, 2-part PSL protection, and localhost domain hint
  //    Subdomain query 'docs.example.com' MUST NOT focus or close apex 'example.com'
  assert.strictEqual((await rpc("tabs.focus", { domain: "docs.example.com" })).ok, false);
  assert.strictEqual((await rpc("tabs.close", { domain: "docs.example.com" })).ok, false);
  assert.strictEqual((await rpc("tabs.close", { domain: "mail.google.com" })).ok, false);
  assert.strictEqual(removedTabs.length, 0);

  //    Apex query 'example.com' matches both apex and subdomain tabs
  const focusEx = await rpc("tabs.focus", { domain: "example.com" });
  assert.strictEqual(focusEx.ok, true);
  assert.strictEqual(focusEx.tab_id, openEx.tab_id);

  //    Open a subdomain tab and verify apex domain matches it without reverse bleed
  mockWindows[0].tabs.push(
    {
      id: 305, windowId: 1, title: "BBC News",
      url: "https://bbc.co.uk/news", active: false, status: "complete",
    },
    {
      id: 306, windowId: 1, title: "Clea UI",
      url: "http://localhost:5173/ui", active: false, status: "complete",
    },
    {
      id: 307, windowId: 1, title: "Running localhost securely",
      url: "https://blog.example.net/post", active: false, status: "complete",
    },
    {
      id: 308, windowId: 1, title: "Sub Docs",
      url: "https://docs.subtest.com/guide", active: false, status: "complete",
    }
  );
  //    open.co.uk must never strip to co.uk and hijack/close bbc.co.uk
  assert.strictEqual((await rpc("tabs.focus", { url: "https://open.co.uk/" })).ok, false);
  assert.strictEqual((await rpc("tabs.close", { domain: "open.co.uk" })).ok, false);
  //    localhost:3000 must never match/close/hijack localhost:5173
  assert.strictEqual((await rpc("tabs.focus", { url: "http://localhost:3000/" })).ok, false);
  assert.strictEqual((await rpc("tabs.close", { url: "http://localhost:3000/" })).ok, false);
  assert.strictEqual(
    ctx.urlsRoughlyMatch("http://localhost:5173/", "http://localhost:3000/"),
    false
  );
  const openLocal3000 = await rpc("tabs.open", {
    url: "http://localhost:3000/app",
    settleTimeoutMs: 80,
  });
  assert.strictEqual(openLocal3000.ok, true);
  assert.strictEqual(openLocal3000.reused, false);
  assert.notStrictEqual(openLocal3000.tab_id, 306);
  //    Bare 'localhost' only matches actual localhost tabs, never title substring on unrelated host
  const onlyBlog = mockWindows[0].tabs.filter((t) => t.id === 307);
  assert.strictEqual(
    ctx.selectBestTab(onlyBlog, { domain: "localhost", requireMatch: true }),
    null
  );
  //    Apex query 'subtest.com' matches subdomain 'docs.subtest.com'
  const focusSub = await rpc("tabs.focus", { domain: "subtest.com" });
  assert.strictEqual(focusSub.ok, true);
  assert.strictEqual(focusSub.tab_id, 308);
  assert.strictEqual(removedTabs.length, 0);

  const focusYt = await rpc("tabs.focus", { domain: "youtube" });
  assert.strictEqual(focusYt.ok, true);
  assert.strictEqual(focusYt.tab_id, 304);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_exe, "-e", harness_js, bg_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node strict domain matching test failed:\n{proc.stderr}"


def test_remote_peer_is_loopback_fails_closed_on_none_and_non_loopback(tmp_path: Path) -> None:
    """_remote_peer_is_loopback MUST fail closed when remote_address is None or non-loopback."""

    class _PeerConn:
        def __init__(self, remote_address: Any) -> None:
            self.remote_address = remote_address

        def respond(self, status: int, body: str) -> tuple[int, str]:
            return (int(status), body)

    class _DummyReq:
        headers: Any = None

    bridge = ExtensionBridge(host="127.0.0.1", port=0, token="t" * 32, token_file=tmp_path / "t")

    for disallowed in (
        None,
        (),
        ("", 8766),
        ("192.168.1.99", 54321),
        ("0.0.0.0", 54321),
        ("::ffff:192.168.1.99", 54321, 0, 0),
    ):
        conn = _PeerConn(disallowed)
        assert _remote_peer_is_loopback(conn) is False, f"Expected False for {disallowed!r}"  # type: ignore[arg-type]
        assert bridge._authenticate(conn, _DummyReq()) == (403, "Forbidden\n")  # type: ignore[arg-type]

    for allowed in (
        ("127.0.0.1", 54321),
        ("127.0.0.2", 54321),
        ("::1", 54321, 0, 0),
        ("::ffff:127.0.0.1", 54321, 0, 0),
    ):
        peer = _PeerConn(allowed)
        assert _remote_peer_is_loopback(peer) is True, f"Expected True for {allowed!r}"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cdp_bridge_multi_tab_restricted_page_fallback_targets_restricted_tab(
    tmp_path: Path,
) -> None:
    """When extension returns restricted_page for a numeric tab_id, CDP fallback picks THAT tab."""
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/multi-tab-restricted\n", encoding="utf-8")

    cdp_state = _MinimalCDPState()
    cdp_state.targets = {
        "cdp-tab-focused-yt": {
            "targetId": "cdp-tab-focused-yt",
            "type": "page",
            "url": "https://www.youtube.com/",
            "title": "YouTube",
            "is_pwa": False,
            "window_id": 50,
            "window_state": "normal",
            "has_focus": True,
            "text": "YouTube unrelated focused tab text",
            "ax_nodes": [
                {
                    "nodeId": "10",
                    "ignored": False,
                    "role": {"value": "button"},
                    "name": {"value": "Unrelated YouTube Button"},
                    "backendDOMNodeId": 901,
                    "properties": [],
                }
            ],
            "history": [
                {"id": 1, "url": "https://www.youtube.com/old", "title": "Old YouTube"},
                {"id": 2, "url": "https://www.youtube.com/", "title": "YouTube"},
            ],
            "history_idx": 1,
        },
        "cdp-tab-settings-root": {
            "targetId": "cdp-tab-settings-root",
            "type": "page",
            "url": "chrome://settings/",
            "title": "Settings",
            "is_pwa": False,
            "window_id": 50,
            "window_state": "normal",
            "has_focus": False,
            "text": "Settings Root Page",
            "ax_nodes": [
                {
                    "nodeId": "20",
                    "ignored": False,
                    "role": {"value": "button"},
                    "name": {"value": "Appearance"},
                    "backendDOMNodeId": 902,
                    "properties": [],
                }
            ],
            "history": [{"id": 10, "url": "chrome://settings/", "title": "Settings"}],
            "history_idx": 0,
        },
        "cdp-tab-settings-privacy": {
            "targetId": "cdp-tab-settings-privacy",
            "type": "page",
            "url": "chrome://settings/privacy",
            "title": "Settings - Privacy",
            "is_pwa": False,
            "window_id": 50,
            "window_state": "normal",
            "has_focus": False,
            "text": "Chrome Privacy Settings Content",
            "ax_nodes": [
                {
                    "nodeId": "30",
                    "ignored": False,
                    "role": {"value": "button"},
                    "name": {"value": "Clear browsing data"},
                    "backendDOMNodeId": 903,
                    "properties": [],
                }
            ],
            "history": [
                {"id": 20, "url": "chrome://settings/", "title": "Settings"},
                {"id": 21, "url": "chrome://settings/privacy", "title": "Settings - Privacy"},
            ],
            "history_idx": 1,
        },
    }

    ext_client = FakeMV3ExtensionClient(browser="chrome")
    ext_client.tabs = {
        101: {
            "id": 101,
            "windowId": 50,
            "windowType": "normal",
            "windowState": "normal",
            "title": "YouTube",
            "url": "https://www.youtube.com/",
            "active": True,
            "focused": True,
            "audible": False,
            "isPwa": False,
            "history": [{"url": "https://www.youtube.com/", "title": "YouTube"}],
            "history_idx": 0,
            "elements": [],
            "text": "YouTube",
        },
        202: {
            "id": 202,
            "windowId": 50,
            "windowType": "normal",
            "windowState": "normal",
            "title": "Settings - Privacy",
            "url": "chrome://settings/privacy",
            "active": False,
            "focused": False,
            "audible": False,
            "isPwa": False,
            "history": [
                {"url": "chrome://settings/", "title": "Settings"},
                {"url": "chrome://settings/privacy", "title": "Settings - Privacy"},
            ],
            "history_idx": 1,
            "elements": [],
            "text": "",
        },
    }

    token_path = tmp_path / "extension_bridge.token"
    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=cdp_state.connector(),
            extension_bridge=ext_bridge,
        )
        try:
            # 1. cdp_snapshot(target_id="202") falls back to cdp-tab-settings-privacy, NOT YouTube
            #    (even if a stale caller title_hint="YouTube" is passed!)
            snap = await cdp_bridge.cdp_snapshot(target_id="202", title_hint="YouTube")
            assert snap["ok"] is True
            assert snap["transport"] == "cdp"
            assert snap["target_id"] == "cdp-tab-settings-privacy"
            assert snap["url"] == "chrome://settings/privacy"
            assert snap["elements"][0]["name"] == "Clear browsing data"

            # 2. read_page_text(target_id="202") reads from cdp-tab-settings-privacy, NOT YouTube
            txt = await cdp_bridge.read_page_text(target_id="202", title_hint="YouTube")
            assert txt["ok"] is True
            assert txt["transport"] == "cdp"
            assert txt["target_id"] == "cdp-tab-settings-privacy"
            assert "Chrome Privacy Settings Content" in txt["text"]

            # 3. cdp_navigate_history("back", target_id="202") navigates cdp-tab-settings-privacy
            hist = await cdp_bridge.cdp_navigate_history(
                "back", target_id="202", title_hint="YouTube"
            )
            assert hist["ok"] is True
            assert hist["transport"] == "cdp"
            assert hist["target_id"] == "cdp-tab-settings-privacy"
            assert hist["before_url"] == "chrome://settings/privacy"
            assert hist["after_url"] == "chrome://settings/"
            assert cdp_state.history_navigated_targets == ["cdp-tab-settings-privacy"]

            # 4. Trailing-slash normalization: chrome://settings (no trailing slash) picks
            #    cdp-tab-settings-root even if cdp-tab-settings-privacy is focused
            cdp_state.targets["cdp-tab-settings-privacy"]["has_focus"] = True
            cdp_state.targets["cdp-tab-focused-yt"]["has_focus"] = False
            ext_client.tabs[203] = {
                "id": 203,
                "windowId": 50,
                "windowType": "normal",
                "windowState": "normal",
                "title": "Settings",
                "url": "chrome://settings",
                "active": False,
                "focused": False,
                "audible": False,
                "isPwa": False,
                "history": [{"url": "chrome://settings", "title": "Settings"}],
                "history_idx": 0,
                "elements": [],
                "text": "",
            }
            snap_root = await cdp_bridge.cdp_snapshot(target_id="203")
            assert snap_root["ok"] is True
            assert snap_root["target_id"] == "cdp-tab-settings-root"

            # 5. If the restricted tab is ABSENT from multi-tab CDP (e.g. chrome://flags closed or
            #    chrome-extension:// filtered out), NEVER hijack unrelated focused YouTube/Settings!
            ext_client.tabs[204] = {
                "id": 204,
                "windowId": 50,
                "windowType": "normal",
                "windowState": "normal",
                "title": "Experiments",
                "url": "chrome://flags/",
                "active": False,
                "focused": False,
                "audible": False,
                "isPwa": False,
                "history": [{"url": "chrome://flags/", "title": "Experiments"}],
                "history_idx": 0,
                "elements": [],
                "text": "",
            }
            cdp_state.history_navigated_targets.clear()
            miss_snap = await cdp_bridge.cdp_snapshot(target_id="204")
            assert miss_snap["ok"] is False
            assert miss_snap["status"] == "restricted_page"
            miss_txt = await cdp_bridge.read_page_text(target_id="204")
            assert miss_txt["ok"] is False
            assert miss_txt["status"] == "restricted_page"
            miss_hist = await cdp_bridge.cdp_navigate_history("back", target_id="204")
            assert miss_hist["ok"] is False
            assert miss_hist["status"] == "restricted_page"
            assert cdp_state.history_navigated_targets == []
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()

    # 6. Verify real extension/background.js tabs.history emits rpcCode === "restricted_page"
    #    with { url, tab_id } on restricted/permission errors (enabling real CDP fallback!)
    node_exe = shutil.which("node")
    assert node_exe is not None
    hist_harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync(process.argv[1], "utf8");
const ctx = {
  console, URL, setTimeout, clearTimeout, setInterval: () => 1, clearInterval: () => {},
  navigator: { userAgent: "Chrome/158.0" },
  WebSocket: class { static OPEN = 1; constructor() {} close() {} },
  chrome: {
    storage: { local: { get: async () => ({}), set: async () => {}, remove: async () => {} } },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
    windows: { get: async () => ({ id: 1, type: "normal", state: "normal", focused: true }) },
    tabs: {
      get: async (tid) => ({
        id: tid, windowId: 1, url: "chrome://settings/privacy",
        title: "Settings - Privacy", active: false,
      }),
      goBack: async () => { throw new Error("Cannot access a chrome:// URL"); },
    },
  },
};
vm.createContext(ctx);
vm.runInContext(src, ctx);
(async () => {
  let caught = null;
  try {
    await ctx.handleRpcMethod("tabs.history", { tabId: 202, direction: "back" });
  } catch (err) {
    caught = err;
  }
  assert.ok(caught, "Expected tabs.history to throw restricted_page");
  assert.strictEqual(caught.rpcCode, "restricted_page");
  assert.strictEqual(caught.rpcData.url, "chrome://settings/privacy");
  assert.strictEqual(caught.rpcData.tab_id, 202);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        [node_exe, "-e", hist_harness_js, str(EXTENSION_DIR / "background.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node tabs.history restricted_page test failed:\n{proc.stderr}"


def test_mv3_dom_act_rejects_disabled_aria_disabled_and_readonly_elements_in_jsdom() -> None:
    """domActInPage rejects set_value/type/clear/select on disabled/aria-disabled/readOnly nodes."""
    node_exe = shutil.which("node")
    assert node_exe is not None
    jsdom_dir = REPO_ROOT / "ui" / "node_modules" / "jsdom"
    if not jsdom_dir.exists():
        pytest.skip("jsdom not available in ui/node_modules")

    harness_js = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");
const { JSDOM } = require(process.argv[2]);

const extDir = process.argv[1];
const bgSrc = fs.readFileSync(path.join(extDir, "background.js"), "utf8");

const bgCtx = {
  console, URL, setTimeout, clearTimeout, setInterval: () => 1, clearInterval: () => {},
  navigator: { userAgent: "Chrome/158.0" },
  WebSocket: class { static OPEN = 1; constructor() {} close() {} },
  chrome: {
    storage: { local: { get: async () => ({}), set: async () => {}, remove: async () => {} } },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    runtime: {
      getManifest: () => ({ version: "0.1.0" }),
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
  },
};
vm.createContext(bgCtx);
vm.runInContext(bgSrc, bgCtx);

const dom = new JSDOM(`<!doctype html><html><body>
  <input id="dis-in" type="text" aria-label="Disabled Input" value="orig-dis" disabled />
  <input id="aria-dis-in" type="text" aria-label="Aria Disabled Input"
         value="orig-aria" aria-disabled="true" />
  <input id="ro-in" type="text" aria-label="ReadOnly Input" value="orig-ro" readonly />
  <textarea id="ro-ta" aria-label="ReadOnly Textarea" readonly>locked-ta</textarea>
  <div id="ce-ro" role="textbox" contenteditable="true"
       aria-label="ReadOnly CE" aria-readonly="true">locked-ce</div>
  <fieldset disabled>
    <legend>
      <input id="legend-in" type="text" aria-label="Legend Input" value="ok-legend" />
    </legend>
    <input id="fs-in" type="text" aria-label="Fieldset Input" value="orig-fs" />
  </fieldset>
  <select id="dis-sel" aria-label="Disabled Select" disabled>
    <option value="a">A</option>
    <option value="b">B</option>
  </select>
  <select id="aria-dis-sel" aria-label="Aria Disabled Select" aria-disabled="true">
    <option value="a">A</option>
    <option value="b">B</option>
  </select>
  <select id="ro-sel" aria-label="ReadOnly Select" aria-readonly="true">
    <option value="a">A</option>
    <option value="b">B</option>
  </select>
  <select id="opt-dis-sel" aria-label="Disabled Option Select">
    <option value="a">A</option>
    <option value="b" disabled>B</option>
  </select>
  <select id="og-dis-sel" aria-label="Disabled Optgroup Select">
    <option value="a">A</option>
    <optgroup disabled><option value="b">B</option></optgroup>
  </select>
  <div id="ce-pt" contenteditable="plaintext-only" aria-label="Plaintext CE">hello</div>
  <div id="ce-pt-ro" contenteditable="plaintext-only"
       aria-label="ReadOnly Plaintext CE" aria-readonly="true">locked-pt</div>
  <button id="dis-btn" disabled>Disabled Btn</button>
  <div id="aria-dis-btn" role="button" aria-disabled="true">Aria Disabled Btn</div>
  <div id="custom-combo" role="combobox"
       aria-label="Disabled Combo" aria-disabled="true">Custom</div>
</body></html>`, { url: "https://app.example.com/form", runScripts: "dangerously" });

const win = dom.window;
const doc = win.document;
win.Element.prototype.getBoundingClientRect = () => ({
  x: 10, y: 10, width: 120, height: 30, top: 10, left: 10, right: 130, bottom: 40,
});

let eventCount = 0;
const watchedIds = [
  "dis-in", "aria-dis-in", "ro-in", "ro-ta",
  "dis-sel", "aria-dis-sel", "ro-sel", "opt-dis-sel", "og-dis-sel",
];
for (const id of watchedIds) {
  const node = doc.getElementById(id);
  node.addEventListener("input", () => { eventCount += 1; });
  node.addEventListener("change", () => { eventCount += 1; });
}
let customComboClicks = 0;
doc.getElementById("custom-combo").addEventListener("click", () => { customComboClicks += 1; });
let disabledBtnClicks = 0;
doc.getElementById("dis-btn").addEventListener("click", () => { disabledBtnClicks += 1; });
doc.getElementById("aria-dis-btn").addEventListener("click", () => { disabledBtnClicks += 1; });

const snapFn = win.eval("(" + bgCtx.domSnapshotInPage.toString() + ")");
const actFn = win.eval("(" + bgCtx.domActInPage.toString() + ")");

(async () => {
  const snap = snapFn({ maxElements: 60, interactiveOnly: false });
  const refByName = (name) => {
    const hit = snap.elements.find((e) => e.name === name);
    assert.ok(hit, `Expected element '${name}' in snapshot`);
    return hit.ref;
  };

  // Disabled input: reject set_value, type, clear
  for (const act of ["set_value", "type", "clear"]) {
    const res = await actFn({ ref: refByName("Disabled Input"), action: act, text: "hack" });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.status, "element_disabled");
    assert.strictEqual(doc.getElementById("dis-in").value, "orig-dis");
  }

  // aria-disabled="true" input: reject set_value, type, clear
  for (const act of ["set_value", "type", "clear"]) {
    const res = await actFn({ ref: refByName("Aria Disabled Input"), action: act, text: "hack" });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.status, "element_disabled");
    assert.strictEqual(doc.getElementById("aria-dis-in").value, "orig-aria");
  }

  // readonly input: reject set_value, type, clear
  for (const act of ["set_value", "type", "clear"]) {
    const res = await actFn({ ref: refByName("ReadOnly Input"), action: act, text: "hack" });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.status, "element_readonly");
    assert.strictEqual(doc.getElementById("ro-in").value, "orig-ro");
  }

  // readonly textarea & aria-readonly contenteditable
  for (const act of ["set_value", "type", "clear"]) {
    const taRes = await actFn({ ref: refByName("ReadOnly Textarea"), action: act, text: "hack" });
    assert.strictEqual(taRes.ok, false);
    assert.strictEqual(taRes.status, "element_readonly");
    assert.strictEqual(doc.getElementById("ro-ta").value, "locked-ta");

    const ceRes = await actFn({ ref: refByName("ReadOnly CE"), action: act, text: "hack" });
    assert.strictEqual(ceRes.ok, false);
    assert.strictEqual(ceRes.status, "element_readonly");
    assert.strictEqual(doc.getElementById("ce-ro").textContent, "locked-ce");
  }

  // Input inside <fieldset disabled>: disabled in snapshot & excluded from interactiveOnly,
  // while input inside the first <legend> of <fieldset disabled> remains enabled per HTML spec
  const fsSnapEl = snap.elements.find((e) => e.name === "Fieldset Input");
  assert.strictEqual(fsSnapEl.disabled, true);
  const legendSnapEl = snap.elements.find((e) => e.name === "Legend Input");
  assert.strictEqual(legendSnapEl.disabled, false);

  const fsRes = await actFn({
    ref: refByName("Fieldset Input"),
    action: "set_value",
    text: "hack",
  });
  assert.strictEqual(fsRes.ok, false);
  assert.strictEqual(fsRes.status, "element_disabled");
  assert.strictEqual(doc.getElementById("fs-in").value, "orig-fs");

  const legendRes = await actFn({
    ref: refByName("Legend Input"),
    action: "set_value",
    text: "updated-legend",
  });
  assert.strictEqual(legendRes.ok, true);
  assert.strictEqual(doc.getElementById("legend-in").value, "updated-legend");

  // Disabled / aria-disabled / aria-readonly <select> and disabled <option>/<optgroup>
  for (const [label, id, expectedStatus] of [
    ["Disabled Select", "dis-sel", "element_disabled"],
    ["Aria Disabled Select", "aria-dis-sel", "element_disabled"],
    ["ReadOnly Select", "ro-sel", "element_readonly"],
  ]) {
    const selRes = await actFn({ ref: refByName(label), action: "select", value: "B" });
    assert.strictEqual(selRes.ok, false);
    assert.strictEqual(selRes.status, expectedStatus);
    assert.strictEqual(doc.getElementById(id).value, "a");

    const setSelRes = await actFn({ ref: refByName(label), action: "set_value", text: "b" });
    assert.strictEqual(setSelRes.ok, false);
    assert.strictEqual(setSelRes.status, expectedStatus);
    assert.strictEqual(doc.getElementById(id).value, "a");
  }

  for (const [label, id] of [
    ["Disabled Option Select", "opt-dis-sel"],
    ["Disabled Optgroup Select", "og-dis-sel"],
  ]) {
    const optSelRes = await actFn({ ref: refByName(label), action: "select", value: "B" });
    assert.strictEqual(optSelRes.ok, false);
    assert.strictEqual(optSelRes.status, "element_disabled");
    assert.strictEqual(doc.getElementById(id).value, "a");

    // set_value on <select> MUST NOT bypass disabled <option>/<optgroup>!
    const optSetRes = await actFn({ ref: refByName(label), action: "set_value", text: "b" });
    assert.strictEqual(optSetRes.ok, false);
    assert.strictEqual(optSetRes.status, "element_disabled");
    assert.strictEqual(doc.getElementById(id).value, "a");

    // type / clear on <select> without empty option are rejected cleanly
    const optTypeRes = await actFn({ ref: refByName(label), action: "type", text: "b" });
    assert.strictEqual(optTypeRes.ok, false);
    assert.strictEqual(optTypeRes.status, "not_editable");
    const optClearRes = await actFn({ ref: refByName(label), action: "clear" });
    assert.strictEqual(optClearRes.ok, false);
    assert.strictEqual(optClearRes.status, "not_editable");
    assert.strictEqual(doc.getElementById(id).value, "a");
  }

  // contenteditable="plaintext-only" is snapshotted, editable, and honors aria-readonly="true"
  const ptRes = await actFn({ ref: refByName("Plaintext CE"), action: "set_value", text: "world" });
  assert.strictEqual(ptRes.ok, true);
  assert.strictEqual(doc.getElementById("ce-pt").textContent, "world");

  const ptRoRes = await actFn({
    ref: refByName("ReadOnly Plaintext CE"),
    action: "set_value",
    text: "hack",
  });
  assert.strictEqual(ptRoRes.ok, false);
  assert.strictEqual(ptRoRes.status, "element_readonly");
  assert.strictEqual(doc.getElementById("ce-pt-ro").textContent, "locked-pt");

  // click / double_click on native disabled & aria-disabled="true" buttons are rejected
  for (const label of ["Disabled Btn", "Aria Disabled Btn"]) {
    for (const act of ["click", "double_click"]) {
      const btnRes = await actFn({ ref: refByName(label), action: act });
      assert.strictEqual(btnRes.ok, false);
      assert.strictEqual(btnRes.status, "element_disabled");
    }
  }
  assert.strictEqual(disabledBtnClicks, 0);

  // interactiveOnly snapshot excludes <fieldset disabled> input & disabled <optgroup> option
  const intSnap = snapFn({ maxElements: 60, interactiveOnly: true });
  assert.ok(!intSnap.elements.some((e) => e.name === "Fieldset Input"));
  assert.ok(intSnap.elements.some((e) => e.name === "Legend Input"));

  // Custom ARIA combobox with aria-disabled="true"
  const comboRef = intSnap.elements.find((e) => e.name === "Disabled Combo");
  assert.strictEqual(comboRef, undefined);
  const fullSnap2 = snapFn({ maxElements: 60, interactiveOnly: false });
  const comboEl = fullSnap2.elements.find((e) => e.name === "Disabled Combo");
  const comboRes = await actFn({ ref: comboEl.ref, action: "select", value: "X" });
  assert.strictEqual(comboRes.ok, false);
  assert.strictEqual(comboRes.status, "element_disabled");
  assert.strictEqual(customComboClicks, 0);

  assert.strictEqual(
    eventCount,
    0,
    "Rejected disabled/readonly mutations must emit zero input/change events"
  );
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    proc = subprocess.run(
        [node_exe, "-e", harness_js, str(EXTENSION_DIR), str(jsdom_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JSDOM disabled/readonly guard test failed:\n{proc.stderr}"


# Keep unused protocol import reference explicit for type checkers
_ = RequestFrame
