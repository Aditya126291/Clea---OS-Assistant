"""Process-wide async/sync Ollama endpoint health circuit breaker.

Tracks per-endpoint ``HEALTHY`` / ``COOLDOWN_OFFLINE`` state with a 60-second
cooldown on connection refused / timeout so ``TaskPlanner``, ``clea_local``,
``EmbeddingProvider``, and ``ConsolidationManager`` fail over in <1 ms instead
of repeatedly stalling 2+ seconds per TCP refusal or starving the asyncio event loop.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

OllamaHealthState = Literal["HEALTHY", "COOLDOWN_OFFLINE"]

DEFAULT_OLLAMA_COOLDOWN_SECONDS = 60.0
_LOCALHOST_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_ollama_endpoint(base_url: str) -> str:
    """Normalize an Ollama URL into a stable ``scheme://host:port`` cache key."""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return "http://127.0.0.1:11434"
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    try:
        parsed = urlparse(cleaned)
        scheme = (parsed.scheme or "http").lower()
        host = (parsed.hostname or "127.0.0.1").lower()
        if host in {"localhost", "::1"}:
            host = "127.0.0.1"
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return f"{scheme}://{host}:{port}"
    except Exception:
        return cleaned.lower()


def is_ollama_localhost_url(base_url: str) -> bool:
    """Return True if *base_url* targets a loopback address."""
    cleaned = (base_url or "").strip()
    if not cleaned:
        return False
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    try:
        host = (urlparse(cleaned).hostname or "").strip().lower()
    except Exception:
        return False
    return host in _LOCALHOST_HOSTS


@dataclass(slots=True)
class OllamaEndpointStatus:
    """Snapshot of a single Ollama endpoint's health circuit-breaker state."""

    endpoint: str
    state: OllamaHealthState
    cooldown_remaining_s: float = 0.0
    consecutive_failures: int = 0
    last_error: str = ""


class OllamaHealthCache:
    """Thread-safe health cache implementing a 60 s ``COOLDOWN_OFFLINE`` circuit breaker."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = DEFAULT_OLLAMA_COOLDOWN_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cooldown_seconds = max(0.05, float(cooldown_seconds))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, object]] = {}

    def _now(self) -> float:
        return float(self._clock())

    def get_status(self, base_url: str) -> OllamaEndpointStatus:
        """Inspect current state (auto-transitioning expired cooldowns back to ``HEALTHY``)."""
        key = normalize_ollama_endpoint(base_url)
        now = self._now()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return OllamaEndpointStatus(endpoint=key, state="HEALTHY")
            state = str(entry.get("state") or "HEALTHY")
            until = float(entry.get("cooldown_until") or 0.0)
            if state == "COOLDOWN_OFFLINE" and now >= until:
                entry["state"] = "HEALTHY"
                entry["cooldown_until"] = 0.0
                state = "HEALTHY"
            remaining = max(0.0, until - now) if state == "COOLDOWN_OFFLINE" else 0.0
            return OllamaEndpointStatus(
                endpoint=key,
                state="COOLDOWN_OFFLINE" if state == "COOLDOWN_OFFLINE" else "HEALTHY",
                cooldown_remaining_s=remaining,
                consecutive_failures=int(entry.get("consecutive_failures") or 0),
                last_error=str(entry.get("last_error") or ""),
            )

    def get_state(self, base_url: str) -> OllamaHealthState:
        """Return ``'HEALTHY'`` or ``'COOLDOWN_OFFLINE'`` for *base_url* in O(1)."""
        return self.get_status(base_url).state

    def is_offline(self, base_url: str) -> bool:
        """Return True iff *base_url* is currently inside its ``COOLDOWN_OFFLINE`` window."""
        return self.get_status(base_url).state == "COOLDOWN_OFFLINE"

    async def check_available(self, base_url: str) -> bool:
        """Async non-blocking check returning False immediately during ``COOLDOWN_OFFLINE``."""
        return not self.is_offline(base_url)

    def remaining_cooldown_seconds(self, base_url: str) -> float:
        """Return remaining seconds in ``COOLDOWN_OFFLINE`` (0.0 if ``HEALTHY``)."""
        return self.get_status(base_url).cooldown_remaining_s

    def mark_offline(
        self,
        base_url: str,
        *,
        error: str = "",
        cooldown_seconds: float | None = None,
    ) -> OllamaEndpointStatus:
        """Trip *base_url* into ``COOLDOWN_OFFLINE`` after a connect failure or timeout."""
        key = normalize_ollama_endpoint(base_url)
        now = self._now()
        cd = (
            self.cooldown_seconds
            if cooldown_seconds is None
            else max(0.05, float(cooldown_seconds))
        )
        with self._lock:
            prev = self._entries.get(key)
            failures = int(prev.get("consecutive_failures") or 0) + 1 if prev else 1
            self._entries[key] = {
                "state": "COOLDOWN_OFFLINE",
                "cooldown_until": now + cd,
                "consecutive_failures": failures,
                "last_error": str(error or "")[:240],
            }
        return self.get_status(base_url)

    def mark_healthy(self, base_url: str) -> OllamaEndpointStatus:
        """Reset *base_url* to ``HEALTHY`` after a successful response."""
        key = normalize_ollama_endpoint(base_url)
        with self._lock:
            self._entries[key] = {
                "state": "HEALTHY",
                "cooldown_until": 0.0,
                "consecutive_failures": 0,
                "last_error": "",
            }
        return self.get_status(base_url)

    def reset(self, base_url: str | None = None) -> None:
        """Clear cached health entries (single endpoint or all endpoints)."""
        with self._lock:
            if base_url is None:
                self._entries.clear()
            else:
                self._entries.pop(normalize_ollama_endpoint(base_url), None)


_GLOBAL_OLLAMA_HEALTH_CACHE = OllamaHealthCache()


def get_ollama_health_cache() -> OllamaHealthCache:
    """Return the process-wide shared ``OllamaHealthCache`` singleton."""
    return _GLOBAL_OLLAMA_HEALTH_CACHE


def reset_ollama_health_cache() -> None:
    """Clear the process-wide shared ``OllamaHealthCache`` (for tests / explicit reset)."""
    _GLOBAL_OLLAMA_HEALTH_CACHE.reset()


__all__ = [
    "DEFAULT_OLLAMA_COOLDOWN_SECONDS",
    "OllamaEndpointStatus",
    "OllamaHealthCache",
    "OllamaHealthState",
    "get_ollama_health_cache",
    "is_ollama_localhost_url",
    "normalize_ollama_endpoint",
    "reset_ollama_health_cache",
]
