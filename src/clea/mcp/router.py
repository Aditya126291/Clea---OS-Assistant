"""Lightweight dynamic MCP tool router for TaskPlanner.

Scores cached MCP tools against a natural-language goal using deterministic
keyword/tag/name/description matching (zero local ML models, zero LLM calls) so
only relevant MCP tools (bounded to ``<= max_tools``) are injected into
``TaskPlanner`` and raw MCP schemas NEVER enter Gemini Live.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from dataclasses import dataclass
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


@functools.lru_cache(maxsize=512)
def _compile_phrase_pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")


def _phrase_matches(term: str, goal_lower: str) -> bool:
    """Return True if ``term`` matches on word boundaries inside ``goal_lower``."""
    if not term or not goal_lower:
        return False
    return bool(_compile_phrase_pattern(term).search(goal_lower))


@dataclass(frozen=True, slots=True)
class _IndexedToolSignals:
    server_lower: str
    server_pattern: re.Pattern[str] | None
    server_tokens: frozenset[str]
    tag_patterns: tuple[re.Pattern[str], ...]
    tag_tokens: frozenset[str]
    name_tokens: frozenset[str]
    desc_tokens: frozenset[str]


@functools.lru_cache(maxsize=1024)
def _index_tool_signals(
    server_name: str,
    tool_name: str,
    title: str,
    description: str,
    tags: tuple[str, ...],
) -> _IndexedToolSignals:
    server_lower = server_name.lower()
    server_pattern = _compile_phrase_pattern(server_lower) if server_lower else None
    server_tokens = frozenset(_tokenize(server_lower.replace("_", " ").replace("-", " ")))

    tag_patterns: list[re.Pattern[str]] = []
    tag_tokens_set: set[str] = set()
    for tag in tags:
        t_low = tag.lower().strip()
        if not t_low:
            continue
        tag_patterns.append(_compile_phrase_pattern(t_low))
        tag_tokens_set.update(_tokenize(t_low.replace("_", " ").replace("-", " ")))

    name_tokens = frozenset(_tokenize(tool_name.replace("_", " ").replace("-", " ")))
    desc_tokens = frozenset(_tokenize(f"{title} {description}"))
    return _IndexedToolSignals(
        server_lower=server_lower,
        server_pattern=server_pattern,
        server_tokens=server_tokens,
        tag_patterns=tuple(tag_patterns),
        tag_tokens=frozenset(tag_tokens_set),
        name_tokens=name_tokens,
        desc_tokens=desc_tokens,
    )


def _score_tool(goal_lower: str, goal_tokens: set[str], tool: McpToolInfo) -> float:
    """Compute a deterministic relevance score for ``tool`` against ``goal``."""
    sig = _index_tool_signals(
        tool.server_name,
        tool.tool_name,
        tool.title,
        tool.description,
        tuple(tool.tags),
    )
    score = 0.0

    if sig.server_pattern is not None and sig.server_pattern.search(goal_lower):
        score += 6.0
    elif sig.server_tokens:
        score += 3.5 * len(goal_tokens & sig.server_tokens)

    # Tag matches (highest signal for domain routing)
    for pat in sig.tag_patterns:
        if pat.search(goal_lower):
            score += 4.5
    if sig.tag_tokens:
        score += 2.5 * len(goal_tokens & sig.tag_tokens)

    # Tool name tokens
    if sig.name_tokens:
        overlap = goal_tokens & sig.name_tokens
        if overlap:
            score += 3.0 * len(overlap)
            # Bonus if all meaningful tool name tokens match
            if overlap == sig.name_tokens:
                score += 2.0

    # Title and description tokens
    if sig.desc_tokens:
        score += 1.0 * len(goal_tokens & sig.desc_tokens)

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
