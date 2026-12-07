"""Lightweight dynamic MCP tool router for TaskPlanner.

Scores cached MCP tools against a natural-language goal using deterministic
keyword/tag/name/description matching (zero local ML models, zero LLM calls) so
only relevant MCP tools (bounded to ``<= max_tools``) are injected into
``TaskPlanner`` and raw MCP schemas NEVER enter Gemini Live.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clea.mcp.host import McpToolInfo

DEFAULT_MAX_MCP_TOOLS = 12

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "do",
        "for",
        "from",
        "get",
        "give",
        "have",
        "i",
        "in",
        "into",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "should",
        "that",
        "the",
        "their",
        "this",
        "to",
        "up",
        "use",
        "using",
        "want",
        "with",
        "would",
        "you",
        "your",
    }
)


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    raw = _TOKEN_RE.findall(text.lower())
    return {tok for tok in raw if len(tok) >= 2 and tok not in _STOP_WORDS}


def _phrase_matches(term: str, goal_lower: str) -> bool:
    """Return True if ``term`` matches on word boundaries inside ``goal_lower``."""
    if not term or not goal_lower:
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", goal_lower))


def _score_tool(goal_lower: str, goal_tokens: set[str], tool: McpToolInfo) -> float:
    """Compute a deterministic relevance score for ``tool`` against ``goal``."""
    score = 0.0

    server_lower = tool.server_name.lower()
    server_tokens = _tokenize(server_lower.replace("_", " ").replace("-", " "))
    if server_lower and _phrase_matches(server_lower, goal_lower):
        score += 6.0
    elif server_tokens:
        score += 3.5 * len(goal_tokens & server_tokens)

    # Tag matches (highest signal for domain routing)
    tag_tokens: set[str] = set()
    for tag in tool.tags:
        t_low = tag.lower().strip()
        if not t_low:
            continue
        if _phrase_matches(t_low, goal_lower):
            score += 4.5
        tag_tokens.update(_tokenize(t_low.replace("_", " ").replace("-", " ")))
    if tag_tokens:
        score += 2.5 * len(goal_tokens & tag_tokens)

    # Tool name tokens
    name_tokens = _tokenize(tool.tool_name.replace("_", " ").replace("-", " "))
    if name_tokens:
        overlap = goal_tokens & name_tokens
        if overlap:
            score += 3.0 * len(overlap)
            # Bonus if all meaningful tool name tokens match
            if overlap == name_tokens:
                score += 2.0

    # Title and description tokens
    desc_tokens = _tokenize(f"{tool.title} {tool.description}")
    if desc_tokens:
        score += 1.0 * len(goal_tokens & desc_tokens)

    return score


def select_tools_for_goal(
    goal: str,
    tools: Sequence[McpToolInfo],
    *,
    max_tools: int = DEFAULT_MAX_MCP_TOOLS,
) -> list[McpToolInfo]:
    """Select up to ``max_tools`` cached MCP tools most relevant to ``goal``."""
    if not goal or not goal.strip() or not tools or max_tools <= 0:
        return []

    cap = min(max(1, int(max_tools)), DEFAULT_MAX_MCP_TOOLS) if max_tools > 0 else 0
    if cap <= 0:
        return []

    goal_lower = goal.lower()
    goal_tokens = _tokenize(goal_lower)
    if not goal_tokens:
        return []

    scored: list[tuple[float, str, McpToolInfo]] = []
    for tool in tools:
        s = _score_tool(goal_lower, goal_tokens, tool)
        if s > 0.0:
            scored.append((s, tool.qualified_name, tool))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:cap]]
