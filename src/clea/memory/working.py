"""Tier 1 working-memory management: artifact TTL expiration and turn-boundary compaction."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from clea.providers.base import LLMProvider, Message

logger = logging.getLogger(__name__)

WORKING_SUMMARY_PREFIX = "[Session Working Summary]"

WORKING_SUMMARY_SYSTEM_PROMPT = (
    "You are Clea's working-memory compactor. Summarize the older conversation turns "
    "into a concise, factual working summary preserving key user goals, decisions, file paths, "
    "tool outcomes, and unresolved items. Output plain bullet points only (no preamble). "
    "STRICT GROUNDING: Summarize ONLY facts, actions, and topics literally stated in the "
    "provided transcript or prior summary. NEVER infer, speculate, extrapolate, or invent "
    "unmentioned topics or details to fill gaps. If the turns are trivial or too short with "
    "no meaningful exchange, write a single literal sentence describing only what was actually "
    "said (or return an empty response)."
)


_SNAPSHOT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "ui_snapshot",
        "os.ui_snapshot",
        "inspect_ui_elements",
        "os.inspect_ui_elements",
    }
)


def compact_superseded_ui_artifacts(
    messages: list[Message],
    *,
    keep_latest_snapshots: int = 1,
    keep_latest_images: int = 1,
    min_snapshot_chars: int = 400,
) -> int:
    """Compact superseded UI element snapshots and stale tool images in-place.

    Keeps the most recent ``keep_latest_snapshots`` snapshot tool results and the most
    recent ``keep_latest_images`` image-bearing tool messages intact so the model always
    sees fresh refs and the latest visual state without re-sending stale payloads on
    every round of a multi-step turn or task.
    """
    compacted = 0
    seen_snapshots = 0
    seen_images = 0

    for msg in reversed(messages):
        if msg.role != "tool":
            continue

        # 1. Drop superseded image bytes from older tool messages (e.g. inspect_screen)
        if msg.image_bytes:
            seen_images += 1
            if seen_images > keep_latest_images:
                msg.image_bytes = None
                msg.image_mime_type = None
                msg._image_b64_cache = None
                content = msg.content or ""
                marker = "[Earlier screenshot dropped; re-call inspect_screen if needed]"
                if marker not in content:
                    msg.content = f"{content}\n{marker}".strip() if content else marker
                compacted += 1

        # 2. Compact superseded ui_snapshot / inspect_ui_elements payloads
        if msg.artifact_expired or msg.is_error:
            continue
        tool_name = (msg.tool_name or "").strip().lower()
        if tool_name not in _SNAPSHOT_TOOL_NAMES:
            continue

        raw = msg.content or ""
        try:
            parsed = json.loads(raw) if raw else None
        except Exception:
            parsed = None

        if isinstance(parsed, dict) and (parsed.get("ok") is False or parsed.get("is_error")):
            continue

        seen_snapshots += 1
        if seen_snapshots <= keep_latest_snapshots:
            continue

        if len(raw) <= min_snapshot_chars:
            continue

        stub: dict[str, Any] | None = None
        if isinstance(parsed, dict):
            nested_snap = (
                parsed.get("snapshot") if isinstance(parsed.get("snapshot"), dict) else None
            )
            source = nested_snap if nested_snap is not None else parsed
            has_bulk = (
                isinstance(parsed.get("elements"), list)
                or isinstance(parsed.get("ocr_elements"), list)
                or isinstance(parsed.get("items"), list)
                or nested_snap is not None
            )
            if has_bulk:
                elements = (
                    parsed.get("elements")
                    if isinstance(parsed.get("elements"), list)
                    else source.get("elements")
                )
                ocr_elements = (
                    parsed.get("ocr_elements")
                    if isinstance(parsed.get("ocr_elements"), list)
                    else source.get("ocr_elements")
                )
                items = (
                    parsed.get("items")
                    if isinstance(parsed.get("items"), list)
                    else source.get("items")
                )
                elem_count = parsed.get("element_count")
                if elem_count is None:
                    elem_count = source.get("element_count")
                if elem_count is None:
                    if isinstance(elements, list):
                        elem_count = len(elements)
                    elif isinstance(items, list):
                        elem_count = len(items)
                stub = {"status": "superseded_snapshot", "superseded": True}
                for key in (
                    "ok",
                    "mode",
                    "window_title",
                    "title",
                    "active_window",
                    "url",
                    "page_url",
                    "app_name",
                    "process_name",
                ):
                    val = parsed.get(key)
                    if val in (None, "") and nested_snap is not None:
                        val = nested_snap.get(key)
                    if val not in (None, ""):
                        stub[key] = val
                if elem_count is not None:
                    stub["element_count"] = elem_count
                if isinstance(ocr_elements, list):
                    stub["ocr_count"] = len(ocr_elements)
                stub["note"] = (
                    "Superseded by a newer snapshot; refs are invalidated. "
                    "Use the latest snapshot or call ui_snapshot()."
                )

        if stub is not None:
            msg.content = json.dumps(stub, ensure_ascii=False)
            msg.artifact_expired = True
            compacted += 1

    return compacted


class WorkingMemoryManager:
    """Manages Tier 1 per-session working memory, tool artifact TTL, and compaction."""

    def __init__(
        self,
        *,
        artifact_char_threshold: int = 1500,
        artifact_ttl_turns: int = 3,
        max_messages: int = 16,
        max_chars: int = 24000,
        keep_recent_turns: int = 6,
        llm_timeout_seconds: float = 15.0,
        provider: LLMProvider | None = None,
    ) -> None:
        self.artifact_char_threshold = max(0, int(artifact_char_threshold))
        self.artifact_ttl_turns = max(1, int(artifact_ttl_turns))
        self.max_messages = max(2, int(max_messages))
        self.max_chars = max(500, int(max_chars))
        self.keep_recent_turns = max(1, int(keep_recent_turns))
        self.llm_timeout_seconds = max(0.05, float(llm_timeout_seconds))
        self.provider = provider

    def tag_tool_artifact(
        self,
        msg: Message,
        *,
        turn_number: int,
        ttl_turns: int | None = None,
    ) -> bool:
        """Tag oversized or image-bearing tool output messages with turn index and TTL."""
        if msg.role != "tool" or msg.artifact_expired:
            return False
        has_image = bool(msg.image_bytes)
        if not has_image and len(msg.content or "") <= self.artifact_char_threshold:
            return False
        msg.turn_index = int(turn_number)
        msg.artifact_ttl_turns = (
            max(1, int(ttl_turns)) if ttl_turns is not None else self.artifact_ttl_turns
        )
        return True

    def expire_artifacts(self, messages: list[Message], *, current_turn: int) -> int:
        """Replace expired large or image-bearing tool artifacts with compact placeholders."""
        expired_count = 0
        for msg in messages:
            if msg.role != "tool" or msg.artifact_expired or msg.turn_index is None:
                continue
            is_tagged_artifact = (
                msg.artifact_ttl_turns is not None
                or bool(msg.image_bytes)
                or len(msg.content or "") > self.artifact_char_threshold
            )
            if not is_tagged_artifact:
                continue
            effective_ttl = (
                msg.artifact_ttl_turns
                if msg.artifact_ttl_turns is not None
                else self.artifact_ttl_turns
            )
            if current_turn - msg.turn_index >= effective_ttl:
                tool_label = msg.tool_name or "tool"
                msg.content = (
                    f"[Expired tool artifact: {tool_label} from turn {msg.turn_index} "
                    f"\u2014 re-run if current state needed]"
                )
                msg.image_bytes = None
                msg.image_mime_type = None
                msg._image_b64_cache = None
                msg.artifact_expired = True
                expired_count += 1
        return expired_count

    def needs_compaction(self, messages: Sequence[Message]) -> bool:
        """Return True when message count or total content chars exceed configured limits."""
        if len(messages) > self.max_messages:
            return True
        total_chars = sum(len(m.content or "") for m in messages)
        return total_chars > self.max_chars

    @staticmethod
    def _is_summary_message(msg: Message) -> bool:
        return msg.role == "user" and (msg.content or "").startswith(WORKING_SUMMARY_PREFIX)

    @staticmethod
    def _extract_prior_summary(messages: Sequence[Message]) -> str:
        parts: list[str] = []
        for msg in messages:
            if msg.role == "user" and (msg.content or "").startswith(WORKING_SUMMARY_PREFIX):
                body = msg.content[len(WORKING_SUMMARY_PREFIX) :].strip()
                if body:
                    parts.append(body)
        return "\n".join(parts).strip()

    @staticmethod
    def _format_turns_for_summary(messages: Sequence[Message]) -> str:
        lines: list[str] = []
        for msg in messages:
            content = (msg.content or "").strip()
            if msg.role == "user":
                lines.append(f"User: {content[:600]}")
            elif msg.role == "assistant":
                if content:
                    lines.append(f"Clea: {content[:600]}")
                if msg.tool_calls:
                    names = ", ".join(tc.name for tc in msg.tool_calls)
                    lines.append(f"Clea called tools: {names}")
            elif msg.role == "tool":
                snippet = content[:200].replace("\n", " ")
                lines.append(f"Tool ({msg.tool_name or 'tool'}): {snippet}")
        return "\n".join(lines)

    @staticmethod
    def _extractive_fallback(prior_summary: str, older_turns: Sequence[Message]) -> str:
        bullets: list[str] = []
        if prior_summary:
            for line in prior_summary.splitlines():
                cleaned = line.strip()
                if cleaned:
                    bullets.append(cleaned if cleaned.startswith("-") else f"- {cleaned}")

        for msg in older_turns:
            text = (msg.content or "").strip()
            if msg.role == "user" and text:
                first_line = " ".join(text.splitlines()[0].split())[:160]
                bullets.append(f"- User: {first_line}")
            elif msg.role == "assistant":
                if text:
                    first_line = " ".join(text.splitlines()[0].split())[:160]
                    bullets.append(f"- Assistant: {first_line}")
                elif msg.tool_calls:
                    names = ", ".join(tc.name for tc in msg.tool_calls)
                    bullets.append(f"- Tools used: {names}")

        if not bullets:
            return "- Earlier conversation context compacted."

        # Keep most recent compact bullets within a bounded working summary budget
        trimmed: list[str] = []
        char_count = 0
        for bullet in reversed(bullets):
            if char_count + len(bullet) + 1 > 1800 and trimmed:
                break
            trimmed.append(bullet)
            char_count += len(bullet) + 1
        trimmed.reverse()
        return "\n".join(trimmed)

    async def _summarize_with_provider(
        self,
        prior_summary: str,
        older_turns: Sequence[Message],
    ) -> str | None:
        if self.provider is None:
            return None

        prompt_parts: list[str] = []
        if prior_summary:
            prompt_parts.append(f"Prior Working Summary:\n{prior_summary}")
        transcript_block = self._format_turns_for_summary(older_turns)
        if transcript_block:
            prompt_parts.append(f"Older Turns to Merge & Summarize:\n{transcript_block}")
        prompt_parts.append(
            "Produce an updated, concise bullet-point working summary grounded strictly "
            "in facts, actions, and topics literally stated in the provided turns (do not "
            "infer or invent unmentioned topics)."
        )
        prompt = "\n\n".join(prompt_parts)

        async def _collect() -> str:
            from clea.providers.base import Message

            parts: list[str] = []
            async for chunk in self.provider.stream_turn(  # type: ignore[union-attr]
                messages=[Message(role="user", content=prompt)],
                tools=[],
                system_prompt=WORKING_SUMMARY_SYSTEM_PROMPT,
            ):
                if chunk.type == "text_delta" and chunk.text:
                    parts.append(chunk.text)
            return "".join(parts).strip()

        try:
            summary = await asyncio.wait_for(_collect(), timeout=self.llm_timeout_seconds)
            return summary.strip() or None
        except TimeoutError:
            logger.warning(
                "Working memory LLM compaction timed out after %.1fs; using extractive fallback",
                self.llm_timeout_seconds,
            )
            return None
        except Exception as exc:
            logger.warning(
                "Working memory LLM compaction failed (%s); using extractive fallback", exc
            )
            return None

    async def compact_if_needed(
        self,
        messages: list[Message],
        *,
        keep_recent_turns: int | None = None,
    ) -> tuple[list[Message], str | None]:
        """Compact older turns into a [Session Working Summary] while keeping recent turns."""
        if not self.needs_compaction(messages):
            return list(messages), None

        keep_turns = max(
            1,
            int(keep_recent_turns) if keep_recent_turns is not None else self.keep_recent_turns,
        )
        user_indices = [
            idx
            for idx, msg in enumerate(messages)
            if msg.role == "user" and not self._is_summary_message(msg)
        ]

        if len(user_indices) <= keep_turns:
            return list(messages), None

        split_idx = user_indices[-keep_turns]
        older = messages[:split_idx]
        recent = messages[split_idx:]
        if not older:
            return list(messages), None

        prior_summary = self._extract_prior_summary(older)
        older_turns = [msg for msg in older if not self._is_summary_message(msg)]
        if not older_turns:
            return list(messages), None

        summary = await self._summarize_with_provider(prior_summary, older_turns)
        if not summary:
            summary = self._extractive_fallback(prior_summary, older_turns)

        from clea.providers.base import Message

        summary_msg = Message(
            role="user",
            content=f"{WORKING_SUMMARY_PREFIX}\n{summary}",
        )
        return [summary_msg, *recent], summary
