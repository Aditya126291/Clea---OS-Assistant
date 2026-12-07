"""MCP (Model Context Protocol) client host, configuration, and dynamic tool router."""

from __future__ import annotations

from clea.mcp.config import (
    DEFAULT_MCP_CONFIG_FILENAME,
    McpRiskTier,
    McpServerConfig,
    McpTransportType,
    default_mcp_config_path,
    load_mcp_config,
)
from clea.mcp.host import McpClientHost, McpServerStatus, McpToolInfo
from clea.mcp.router import DEFAULT_MAX_MCP_TOOLS, select_tools_for_goal

__all__ = [
    "DEFAULT_MAX_MCP_TOOLS",
    "DEFAULT_MCP_CONFIG_FILENAME",
    "McpClientHost",
    "McpRiskTier",
    "McpServerConfig",
    "McpServerStatus",
    "McpToolInfo",
    "McpTransportType",
    "default_mcp_config_path",
    "load_mcp_config",
    "select_tools_for_goal",
]
