"""MCP server configuration loader for Clea.

Reads optional MCP server definitions from an injectable JSON path defaulting to
``<data_dir>/mcp_servers.json`` (``%LOCALAPPDATA%\\clea\\mcp_servers.json`` on Windows).
A missing config file cleanly disables MCP with zero startup error and NEVER writes
anything to disk.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from clea.paths import default_data_dir

logger = logging.getLogger(__name__)

DEFAULT_MCP_CONFIG_FILENAME = "mcp_servers.json"

McpTransportType = Literal["stdio", "streamable_http"]
McpRiskTier = Literal["read_only", "reversible", "mutating"]

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


class McpServerConfig(BaseModel):
    """Typed configuration for a single external MCP server."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=64)
    transport: McpTransportType
    enabled: bool = True

    # stdio transport fields
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None

    # streamable_http transport fields
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    # routing and safety metadata
    tags: list[str] = Field(default_factory=list)
    risk_tier: McpRiskTier = "reversible"
    connect_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    call_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    lazy: bool = False

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SERVER_NAME_RE.match(cleaned):
            raise ValueError(
                f"Invalid MCP server name {value!r}: must match {_SERVER_NAME_RE.pattern}."
            )
        if "__" in cleaned:
            raise ValueError(
                f"Invalid MCP server name {value!r}: double underscore '__' is reserved."
            )
        return cleaned

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [t.strip().lower() for t in value.split(",") if t.strip()]
        if isinstance(value, list):
            out: list[str] = []
            for item in value:
                s = str(item).strip().lower()
                if s and s not in out:
                    out.append(s)
            return out
        return []

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> McpServerConfig:
        if self.transport == "stdio":
            if not self.command or not self.command.strip():
                raise ValueError(
                    f"MCP stdio server '{self.name}' requires a non-empty 'command'."
                )
            self.command = self.command.strip()
        elif self.transport == "streamable_http":
            if not self.url or not self.url.strip():
                raise ValueError(
                    f"MCP streamable_http server '{self.name}' requires a non-empty 'url'."
                )
            cleaned_url = self.url.strip()
            if not cleaned_url.lower().startswith(("http://", "https://")):
                raise ValueError(
                    f"MCP streamable_http server '{self.name}' url must start with http:// or https://."
                )
            self.url = cleaned_url
        return self


def default_mcp_config_path(data_dir: Path | None = None) -> Path:
    """Return the default path to ``mcp_servers.json`` without creating parent dirs."""
    return (data_dir or default_data_dir()) / DEFAULT_MCP_CONFIG_FILENAME


def _infer_transport(raw: dict[str, Any]) -> str | None:
    explicit = raw.get("transport") or raw.get("type")
    if isinstance(explicit, str) and explicit.strip():
        norm = explicit.strip().lower().replace("-", "_")
        if norm in {"http", "streamable_http", "streamablehttp"}:
            return "streamable_http"
        if norm == "stdio":
            return "stdio"
        return norm
    if raw.get("command"):
        return "stdio"
    if raw.get("url"):
        return "streamable_http"
    return None


def _parse_server_entries(payload: Any) -> list[tuple[str | None, dict[str, Any]]]:
    """Normalize supported JSON layouts into ``(optional_name, entry_dict)`` pairs."""
    if not isinstance(payload, dict):
        return []
    raw_servers = payload.get("mcpServers")
    if raw_servers is None:
        raw_servers = payload.get("servers")
    if raw_servers is None:
        return []

    entries: list[tuple[str | None, dict[str, Any]]] = []
    if isinstance(raw_servers, dict):
        for key, val in raw_servers.items():
            if isinstance(val, dict):
                entries.append((str(key), val))
            else:
                logger.warning("Ignoring non-object MCP server entry '%s'.", key)
    elif isinstance(raw_servers, list):
        for idx, item in enumerate(raw_servers):
            if isinstance(item, dict):
                entries.append((None, item))
            else:
                logger.warning("Ignoring non-object MCP server entry at index %d.", idx)
    return entries


def load_mcp_config(
    path: Path | None = None,
    *,
    data_dir: Path | None = None,
) -> list[McpServerConfig]:
    """Load MCP server definitions from JSON; missing file cleanly returns an empty list."""
    cfg_path = path if path is not None else default_mcp_config_path(data_dir)
    if not cfg_path.exists():
        logger.debug("MCP config not found at %s; MCP host disabled.", cfg_path)
        return []

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read MCP config at %s (%s); MCP host disabled.", cfg_path, exc)
        return []

    configs: list[McpServerConfig] = []
    seen_names: set[str] = set()
    for map_name, entry in _parse_server_entries(payload):
        merged = dict(entry)
        if map_name and not merged.get("name"):
            merged["name"] = map_name
        transport = _infer_transport(merged)
        if transport is not None:
            merged["transport"] = transport
        try:
            cfg = McpServerConfig.model_validate(merged)
        except Exception as exc:
            logger.warning(
                "Skipping invalid MCP server config entry '%s': %s",
                merged.get("name") or map_name or "<unnamed>",
                exc,
            )
            continue
        if cfg.name in seen_names:
            logger.warning("Skipping duplicate MCP server config '%s'.", cfg.name)
            continue
        seen_names.add(cfg.name)
        configs.append(cfg)

    return configs
