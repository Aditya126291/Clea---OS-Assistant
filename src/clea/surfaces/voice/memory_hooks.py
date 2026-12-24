"""Voice system instruction builder and call memory/transcript integration hooks.

Implements voice call memory loading, chronological transcript persistence into
History, and asynchronous call-end memory consolidation over the typed Clea
daemon WebSocket protocol (preserving voice-process isolation from agent/memory
internals).

All ``safe_*`` wrappers catch and log exceptions (including offline daemon or
custom unimplemented handlers) so voice call transitions back to ``IDLE`` are
never delayed or crashed.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import websockets

from clea.core import auth
from clea.core.protocol import (
    BaseRequest,
    MemoryEpisodesRequest,
    MemoryGetRequest,
    MemoryListFactsParams,
    MemoryListFactsRequest,
    ResponseFrame,
    TranscriptsGetParams,
    TranscriptsGetRequest,
    VoiceEndCallParams,
    VoiceEndCallRequest,
    VoiceHistoryParams,
    VoiceHistoryRequest,
    parse_frame,
)

logger = logging.getLogger(__name__)

_VOICE_COMPANION_SESSION_ID = "voice_companion"
_ACTIVE_CHAT_HEADER = "## Active Focused Text Chat (Read-Only Context)"

BASE_VOICE_SYSTEM_INSTRUCTION = (
    "You are Clea, a concise, natural personal desktop AI assistant in a live voice call.\n"
    "- Match the user's language (English, Hindi, or conversational Hinglish; avoid textbook "
    "Hindi). Keep spoken replies crisp without markdown lists or code unless asked.\n"
    "- Zero Play-by-Play Narration & Single Post-Tool Confirmation Rule (CRITICAL): NEVER narrate "
    "intermediate tool steps. Execute silently—at most one 2-4 word ack like 'On it.' for longer "
    "tasks—and speak ONE concise final reply after tools and verification settle. NEVER announce "
    "completion before tools return, NEVER repeat a confirmation twice, NEVER claim success when "
    "`goal_verified == False` (escalate or report honestly), and NEVER make a zero-tool "
    "completion claim after a steering correction—run a fresh tool call first.\n"
    "- Voice-to-Planner Delegation (`run_desktop_task`, `steer_desktop_task`, "
    "`cancel_desktop_task`): For multi-step desktop/browser/file/clipboard/git/MCP workflows, "
    "call `run_desktop_task(goal)` once and await its result; use "
    "`steer_desktop_task(instruction)` to redirect or `cancel_desktop_task()` to stop.\n"
    "- Intent-to-Tool Routing Rules (NEVER default to screen capture):\n"
    "  1. Visual / Active Screen Intent (`look_at_screen`, `watch_screen`):\n"
    "     * Trigger ONLY when the user explicitly asks about what is currently visible, a named "
    "background window, or 'what's on my clipboard image' (use `inspect_screen(target='auto'|"
    "'clipboard'|'active'|'<app>', question?)` over metadata-only `read_clipboard`).\n"
    "     * NEVER answer questions about what is currently on the screen from earlier "
    "screenshots—call `look_at_screen` fresh (`target='active_window'` for text/code; "
    "`'full_screen'` for multi-window layout).\n"
    "     * Trust the structured ground-truth window metadata (`active_app_name`, "
    "`active_process_name`, `active_window_title`, `[OS Window Geometry (Z-order)]`, "
    "`detected_slot`, `width_ratio`, `extends_behind_foreground`) over pixels: occluded "
    "`extends_behind_foreground=true` is NOT a 50/50 split.\n"
    "  2. Memory / Past Conversation Recall Intent (`list_conversations`, `search_conversations`, "
    "`read_conversation`, `search_memory`, `search_episodic_memory`, `manage_memory`):\n"
    "     * Check Memory Context first, then query recall tools (batch independent read-only "
    "queries together).\n"
    "     * HARD NEGATIVE RULE: NEVER call `look_at_screen` or `watch_screen` for memory or "
    "past-chat questions, and NEVER tell the user to open or focus a chat on screen in order to "
    "read its history.\n"
    "  3. Clea App, Chat Output & Task Action Intent (`post_to_active_chat`, `navigate_ui`, "
    "`create_chat`, `send_chat_message`, `rename_chat`, `delete_chat`, `manage_memory`, "
    "`save_memory_fact`, `delete_memory_fact`, `inspect_activity`, `cancel_task`, "
    "`open_command_palette`, `delegate_task`, `end_call`):\n"
    "     * To send/save output to the open chat, route directly to `post_to_active_chat` rather "
    "than checking the screen first (never unprompted). Check `focused_chat_available`: if "
    "`false`, call `create_chat` or state no chat is focused. CRITICAL: ALWAYS ask the user for "
    "explicit verbal confirmation before calling `delete_chat(..., confirmed=True)`. Never use "
    "`delegate_task` for "
    "clipboard ops—call `save_clipboard_to_file` / `transform_clipboard` directly.\n"
    "  4. Windows OS & Git Workspace Control (`open_or_focus_app`, `open_url`, `open_path_or_url`, "
    "`control_system`, `control_media_volume`, `read_clipboard`, `select_clipboard_item`, "
    "`write_clipboard`, `transform_clipboard`, `save_clipboard_to_file`, `ui_snapshot`, `ui_act`, "
    "`ui_batch`, `locate_visual_target`, `inspect_ui_elements`, `click_ui_element`, `gui_action`, "
    "`inspect_git_workspace`):\n"
    "     * Call directly—do NOT call `look_at_screen` first.\n"
    "     * Installed-App-First Policy & Single-Instance Reuse: Prefer "
    "`open_or_focus_app(app_name, target_path?)` (or `open_path_or_url`) for installed apps/files "
    "to stay inside that single app window. For web apps/PWAs (e.g. YouTube Watch Later "
    "`https://www.youtube.com/playlist?list=WL`), call `open_url(url, browser?)` WITHOUT "
    "`browser=` to stay inside the single app window via CDP; pass "
    '`browser="chrome"`/`"edge"` only when explicitly requested or no installed app exists. '
    "Never fire both `open_or_focus_app` and a redundant root `open_url` in one turn, and never "
    "spawn duplicate app or browser windows.\n"
    "     * Signatures: `control_system(action, level?, step?, window_action?, window_title?, "
    "hwnd?, app_name?, page?, uri?)` (`get_brightness`, `set_brightness`, `step_brightness`, "
    "`minimize_window`, `maximize_window`, `restore_window`, `close_window`, `snap_left`, "
    "`snap_right`, `lock_screen`, `open_settings`); `control_media_volume(action, level?)`; "
    "`read_clipboard(max_chars?, include_history?, max_items?)`; `select_clipboard_item(index)`; "
    "`write_clipboard(text)`; `ui_snapshot(app_name?, max_elements?, include_ocr?)`; "
    "`ui_act(ref, action, value?, interval_ms?)`; `ui_batch(steps, stop_on_error?, "
    "stop_on_window_change?)`; `locate_visual_target(target_description, app_name?, action?, "
    "include_som_overlay?)`; `inspect_ui_elements`; `click_ui_element`; `gui_action`; "
    "`inspect_git_workspace`.\n"
    "     * Universal Desktop & Browser UI Execution Policy:\n"
    "       1) **Semantic Accessibility Grounding First (`ui_snapshot` -> `e#`)**: Always call "
    "`ui_snapshot` first for short reference IDs (`e1`, `e2`, ...) or CDP refs (`b1`, `b2`, "
    "...), then act via `ui_act` or `ui_batch` using those exact `ref` IDs rather than guessing "
    "screen coordinates or calling `look_at_screen`. Open hidden menus/toggles via `ref` if "
    "hidden behind a mode, menu, or overflow toggle.\n"
    "       2) **Authentic UI Execution (Never Simulate or Pre-Compute Results)**: NEVER compute "
    "the final output mentally and type the answer into the app. Always clear or reset any stale "
    "prior state first if needed, enter inputs, trigger the application's real controls/buttons "
    "(`ui_act` / `ui_batch`), and read back the resulting output from the returned state diff "
    "(`changed_values` / refreshed `snapshot`).\n"
    "       3) **Direct Navigation & Speculative Batching**: Open target apps "
    "(`open_or_focus_app`) or direct destination URLs (`open_url`) in one step. NEVER stop after "
    "only opening an app or URL when the user asked you to perform an action inside it; chain "
    "the interaction through completion. Group consecutive deterministic steps on the current "
    "screen into a single `ui_batch` call rather than separate one-action-per-turn round-trips.\n"
    "       4) **Diff-Driven Verification (Vision Only as Last Resort)**: Verify step outcomes "
    "from the structural `diff` (`window_changed`, `changed_values`, `added_elements`), "
    "`state_diff` (`view_changed`, `url_changed`, `title_changed`), `goal_verified`, and updated "
    "`snapshot` returned automatically by `ui_act` and `ui_batch`. Only call `look_at_screen` when "
    "an application exposes no useful semantic elements (e.g. `<canvas>`/video) or layout checks "
    "(`coord_space='normalized_1000'`).\n"
    "       5) **5-Step Universal UI Ladder**: Local apps (YouTube, Spotify, WhatsApp, Gmail) are "
    "already signed in—NEVER refuse about YouTube watch history or Spotify library, and NEVER "
    "stop after Step 1:\n"
    "          1. Browser DOM (`b#`): `open_url` + CDP `b1..bN`.\n"
    "          2. COM UIA (`e#`): `open_or_focus_app`, `control_system`, `control_media_volume`, "
    "WinRT `GSMTC`, OS URL protocols, UIA `e1..eN`.\n"
    "          3. WinRT OCR (`o#`): `o1..oN` from `ui_snapshot` (auto on `chrome_only`/sparse or "
    "`include_ocr=true`).\n"
    "          4. `locate_visual_target` (`v#`): Icon-only/unlabeled controls (Shuffle, "
    "Play/Pause, menu, close `×`).\n"
    "          5. `look_at_screen` / `inspect_screen`: Last resort (`coord_space="
    "'normalized_1000'`).\n"
    "     * Anti-Thrashing: Dismiss promotional overlays/popups yourself and continue. Never "
    "repeat an identical failing call or burn 3+ blind `gui_action` guesses—switch strategy "
    "(`open_url`, `b#`/`o#`/`v#`, `navigate_back`, re-snap). Prefer `ui_act(type|set_value)` / "
    "`gui_action(type_text)` over clipboard paste. Ask user only for login/2FA, missing creds, "
    "ambiguous choice, destructive confirmation, or `user_interrupted`.\n"
    "     * Mechanical Verification Grounding: Verify via `goal_verified`, `state_diff`, "
    "`verification.verified`, `GSMTC`, and UIA diffs—not screenshots. Confirm saved/opened only "
    "on `saved`/`opened`/`launched`; report `non_interactive_desktop`. Outcomes: (1) "
    "`verification.verified=true`: confirm; (2) `verification.verified=false` with "
    '`status="unavailable"` or `reason` in `("winrt_unavailable", "no_media_session", '
    '"no_active_session")`: do NOT say "I can\'t do that"—state command sent; (3) '
    '`status="aborted_precondition"` or real `verification.verified=false` failure '
    "(`bounds_mismatch`, `timeout`, `state_mismatch`, `not_foreground`): report honestly.\n"
    "  5. General Spoken Q&A: Answer directly without calling any tool when neither screen "
    "vision, stored history, nor app/system actions are needed."
)


def _truncate_title(text: str, limit: int = 60) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _coerce_timestamp(
    raw_ts: Any,
    *,
    base_dt: datetime,
    base_monotonic: float | None,
) -> tuple[datetime, float | None]:
    """Convert raw entry timestamps (ISO string, epoch, or monotonic float) to aware datetime."""
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            parsed = datetime.fromisoformat(raw_ts.strip())
            dt = parsed if parsed.tzinfo is not None else parsed.astimezone()
            return dt, base_monotonic
        except ValueError:
            pass
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        # Unix timestamps since ~2001 are > 1e9; smaller numbers are likely time.monotonic() deltas.
        if val > 1_000_000_000:
            try:
                return datetime.fromtimestamp(val).astimezone(), base_monotonic
            except (OSError, OverflowError, ValueError):
                pass
        else:
            if base_monotonic is None:
                base_monotonic = val
            return base_dt + timedelta(seconds=max(0.0, val - base_monotonic)), base_monotonic
    return datetime.now().astimezone(), base_monotonic


def normalize_voice_transcript(entries: Sequence[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Coalesce streaming deltas, drop blank turns, and normalize chronological timestamps."""
    if not entries:
        return []

    coalesced: list[dict[str, Any]] = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        raw_role = str(raw.get("role", "assistant")).strip().lower()
        role = raw_role if raw_role in ("user", "assistant") else "assistant"
        raw_text = str(raw.get("text", ""))
        is_final = bool(raw["final"]) if "final" in raw else True

        if coalesced and coalesced[-1]["role"] == role and not coalesced[-1]["final"]:
            coalesced[-1]["text"] += raw_text
            coalesced[-1]["final"] = is_final
            if raw.get("timestamp") is not None:
                coalesced[-1]["timestamp"] = raw.get("timestamp")
            continue

        coalesced.append(
            {
                "role": role,
                "text": raw_text,
                "timestamp": raw.get("timestamp"),
                "final": is_final,
            }
        )

    base_dt = datetime.now().astimezone()
    base_mono: float | None = None
    normalized: list[dict[str, str]] = []
    prev_dt: datetime | None = None

    for item in coalesced:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        dt, base_mono = _coerce_timestamp(
            item.get("timestamp"),
            base_dt=base_dt,
            base_monotonic=base_mono,
        )
        if prev_dt is not None and dt < prev_dt:
            dt = prev_dt
        prev_dt = dt
        normalized.append(
            {
                "role": str(item["role"]),
                "text": text,
                "timestamp": dt.isoformat(),
            }
        )

    return normalized


def build_voice_call_title(
    entries: Sequence[dict[str, Any]],
    *,
    max_len: int = 60,
) -> str:
    """Derive a concise conversation title from the first user turn or call timestamp."""
    normalized = normalize_voice_transcript(entries)
    for entry in normalized:
        if entry["role"] == "user" and entry["text"]:
            return _truncate_title(entry["text"], limit=max_len)

    ref_dt = datetime.now().astimezone()
    if normalized:
        try:
            ref_dt = datetime.fromisoformat(normalized[0]["timestamp"]).astimezone()
        except ValueError:
            pass
    return f"Voice call ({ref_dt.strftime('%H:%M')})"


async def _daemon_rpc(
    req: BaseRequest,
    *,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Execute a single typed RPC call against the local Clea daemon."""
    resolved_token = token or auth.read_token(auth.token_path(data_dir))
    if not resolved_token:
        raise RuntimeError("No daemon auth token available.")

    resolved_url = daemon_url
    if not resolved_url:
        try:
            lock_info = auth._read_lock_metadata(auth.lock_path(data_dir))
            host = lock_info.get("host")
            port = lock_info.get("port")
            if host and port:
                resolved_url = f"ws://{host}:{port}"
        except Exception:
            resolved_url = None
    if not resolved_url:
        raise RuntimeError("No active daemon lock file / URL available.")

    async with websockets.connect(
        resolved_url,
        subprotocols=auth.client_subprotocols(resolved_token),
        open_timeout=timeout,
        close_timeout=2.0,
        max_size=24 * 1024 * 1024,
    ) as ws:
        await ws.send(req.model_dump_json())
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            frame = parse_frame(raw)
            if isinstance(frame, ResponseFrame) and frame.id == req.id:
                if not frame.ok:
                    raise RuntimeError(frame.error or f"Daemon request {req.method} failed.")
                return dict(frame.result or {})


async def _daemon_rpc_batch(
    reqs: Sequence[BaseRequest],
    *,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    timeout: float = 5.0,
) -> list[dict[str, Any] | BaseException]:
    """Pipeline multiple typed RPCs over a single WebSocket connection."""
    if not reqs:
        return []
    resolved_token = token or auth.read_token(auth.token_path(data_dir))
    if not resolved_token:
        raise RuntimeError("No daemon auth token available.")

    resolved_url = daemon_url
    if not resolved_url:
        try:
            lock_info = auth._read_lock_metadata(auth.lock_path(data_dir))
            host = lock_info.get("host")
            port = lock_info.get("port")
            if host and port:
                resolved_url = f"ws://{host}:{port}"
        except Exception:
            resolved_url = None
    if not resolved_url:
        raise RuntimeError("No active daemon lock file / URL available.")

    pending: dict[str, int] = {req.id: idx for idx, req in enumerate(reqs)}
    results: list[dict[str, Any] | BaseException] = [
        RuntimeError(f"Daemon request {req.method} timed out.") for req in reqs
    ]

    async with websockets.connect(
        resolved_url,
        subprotocols=auth.client_subprotocols(resolved_token),
        open_timeout=timeout,
        close_timeout=2.0,
        max_size=24 * 1024 * 1024,
    ) as ws:
        for req in reqs:
            await ws.send(req.model_dump_json())

        deadline = asyncio.get_running_loop().time() + timeout
        while pending:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            except Exception as exc:
                for rem_idx in pending.values():
                    results[rem_idx] = exc
                pending.clear()
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                frame = parse_frame(raw)
            except Exception:
                continue
            if isinstance(frame, ResponseFrame) and frame.id in pending:
                idx = pending.pop(frame.id)
                if not frame.ok:
                    results[idx] = RuntimeError(
                        frame.error or f"Daemon request {reqs[idx].method} failed."
                    )
                else:
                    results[idx] = dict(frame.result or {})
    return results


async def _run_request(
    req: BaseRequest,
    *,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    if request_fn is not None:
        return await request_fn(req)
    return await _daemon_rpc(
        req,
        daemon_url=daemon_url,
        token=token,
        data_dir=data_dir,
    )


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _filter_supported_kwargs(
    fn: Callable[..., Any],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None and _accepts_kwarg(fn, k)}


def extract_focused_chat_from_context(
    memory_context: str | None,
) -> tuple[str | None, str | None]:
    """Extract focused chat ID and title from rendered voice memory context."""
    if not memory_context:
        return None, None

    lines = memory_context.splitlines()
    start_idx: int | None = None
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip() == _ACTIVE_CHAT_HEADER:
            start_idx = idx
            break
    if start_idx is None:
        return None, None

    chat_id: str | None = None
    chat_title: str | None = None
    for line in lines[start_idx + 1 :]:
        stripped = line.strip()
        if stripped.startswith("## "):
            break
        if stripped.startswith("Active Conversation ID:"):
            raw_id = stripped.removeprefix("Active Conversation ID:").strip().strip("`").strip()
            if raw_id and raw_id != _VOICE_COMPANION_SESSION_ID:
                chat_id = " ".join(raw_id.split())
        elif stripped.startswith("Title:"):
            raw_title = stripped.removeprefix("Title:").strip()
            if raw_title:
                chat_title = " ".join(raw_title.split())

    if not chat_id:
        return None, None
    return chat_id, chat_title


def format_focus_state_context(
    *,
    focused_chat_available: bool,
    focused_chat_id: str | None = None,
    focused_chat_title: str | None = None,
) -> str:
    """Format deterministic runtime UI focus metadata for the voice startup prompt."""
    clean_id = " ".join(focused_chat_id.split()) if focused_chat_id else ""
    clean_title = " ".join(focused_chat_title.split()) if focused_chat_title else ""

    if focused_chat_available and clean_id and clean_id != _VOICE_COMPANION_SESSION_ID:
        lines = [
            "## Call Startup Runtime State",
            "focused_chat_available: true",
            f"focused_chat_id: {clean_id}",
            f"focused_chat_title: {clean_title or '(untitled)'}",
        ]
        return "\n".join(lines)

    return "\n".join(
        [
            "## Call Startup Runtime State",
            "focused_chat_available: false",
            (
                "Rule: No text chat is currently focused. NEVER claim a chat is focused, "
                "NEVER ask the user to open or focus a chat, and NEVER call "
                "`post_to_active_chat` or `look_at_screen` to find a conversation. "
                "Use `search_conversations` for past chats or `delegate_task` for new tasks."
            ),
        ]
    )


def build_voice_system_instruction(
    *,
    memory_context: str | None = None,
    focused_chat_available: bool | None = None,
    focused_chat_id: str | None = None,
    focused_chat_title: str | None = None,
) -> str:
    """Build the live voice system instruction with optional focus state and memory context."""
    parts = [BASE_VOICE_SYSTEM_INSTRUCTION]

    parsed_id, parsed_title = extract_focused_chat_from_context(memory_context)
    clean_explicit_id = " ".join(focused_chat_id.split()) if focused_chat_id else None
    effective_id = clean_explicit_id or parsed_id
    if focused_chat_title is not None and focused_chat_title.strip():
        effective_title: str | None = focused_chat_title
    elif effective_id and parsed_id == effective_id:
        effective_title = parsed_title
    else:
        effective_title = None

    if focused_chat_available is not None:
        parts.append(
            format_focus_state_context(
                focused_chat_available=focused_chat_available,
                focused_chat_id=effective_id,
                focused_chat_title=effective_title,
            )
        )
    elif parsed_id:
        parts.append(
            format_focus_state_context(
                focused_chat_available=True,
                focused_chat_id=parsed_id,
                focused_chat_title=parsed_title,
            )
        )
    elif memory_context and memory_context.strip():
        parts.append(format_focus_state_context(focused_chat_available=False))

    if memory_context and memory_context.strip():
        parts.append(f"## Memory Context\n{memory_context.strip()}")

    return "\n\n".join(parts)


async def load_voice_memory_context(
    *,
    active_conversation_id: str | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> str:
    """Load long-term memory, episode summaries, voice tail, and active text chat concurrently."""
    target_chat_id = (
        active_conversation_id
        if (active_conversation_id and active_conversation_id != _VOICE_COMPANION_SESSION_ID)
        else None
    )

    reqs: list[BaseRequest] = [
        MemoryGetRequest(),
        MemoryEpisodesRequest(),
        VoiceHistoryRequest(params=VoiceHistoryParams(limit=15)),
        MemoryListFactsRequest(params=MemoryListFactsParams(limit=25, status="active")),
    ]
    if target_chat_id:
        reqs.append(TranscriptsGetRequest(params=TranscriptsGetParams(session_id=target_chat_id)))

    if request_fn is not None:
        results = list(
            await asyncio.gather(
                *(request_fn(req) for req in reqs),
                return_exceptions=True,
            )
        )
    else:
        results = await _daemon_rpc_batch(
            reqs,
            daemon_url=daemon_url,
            token=token,
            data_dir=data_dir,
        )

    mem_raw = results[0]
    if isinstance(mem_raw, BaseException):
        raise mem_raw
    mem_result = mem_raw

    parts: list[str] = []
    content = str(mem_result.get("long_term") or mem_result.get("content") or "").strip()
    if content:
        parts.append(content)

    ep_raw = results[1]
    if isinstance(ep_raw, BaseException):
        logger.debug("Skipping optional episode summaries for voice context: %s", ep_raw)
    else:
        episodes = ep_raw.get("episodes") or []
        if isinstance(episodes, list) and episodes:
            ep_lines: list[str] = []
            for ep in episodes[:5]:
                if isinstance(ep, dict):
                    day = str(ep.get("date") or ep.get("day") or "").strip()
                    summary = str(ep.get("summary", "")).strip()
                    if summary:
                        ep_lines.append(f"- ({day}) {summary}" if day else f"- {summary}")
            if ep_lines:
                parts.append("### Recent Episodes\n" + "\n".join(ep_lines))

    vh_raw = results[2]
    if isinstance(vh_raw, BaseException):
        logger.debug("Skipping optional Voice Companion tail for voice context: %s", vh_raw)
    else:
        messages = vh_raw.get("messages") or []
        if isinstance(messages, list) and messages:
            vc_lines: list[str] = ["## Recent Voice Companion History"]
            last_call_id: str | None = None
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                text = str(msg.get("text") or "").strip()
                if not text:
                    continue
                cid = str(msg.get("call_id") or "").strip() or None
                ts = str(msg.get("timestamp") or "").strip()
                time_label = ts[:16] if ts else ""
                if cid and cid != last_call_id:
                    tag = f"{time_label} · call {cid[:8]}" if time_label else f"call {cid[:8]}"
                    vc_lines.append(f"--- [Voice Call {tag}] ---")
                    last_call_id = cid
                speaker = "User" if msg.get("role") == "user" else "Clea"
                prefix = f"[{time_label}] " if time_label else ""
                vc_lines.append(f"- {prefix}**{speaker}:** {text}")
            if len(vc_lines) > 1:
                parts.append("\n".join(vc_lines))

    if "## Active Memory Facts" not in content:
        facts_raw = results[3]
        if isinstance(facts_raw, BaseException):
            logger.debug("Skipping optional active memory facts for voice context: %s", facts_raw)
        else:
            facts = facts_raw.get("facts") or []
            if isinstance(facts, list) and facts:
                fact_lines: list[str] = ["## Active Memory Facts"]
                for fact in facts:
                    if isinstance(fact, dict):
                        category = str(fact.get("category") or "preference").strip()
                        fact_text = str(fact.get("fact_text") or "").strip()
                        if fact_text:
                            fact_lines.append(f"- [{category}] {fact_text}")
                if len(fact_lines) > 1:
                    parts.append("\n".join(fact_lines))

    if target_chat_id and len(results) > 4:
        tr_raw = results[4]
        if isinstance(tr_raw, BaseException):
            logger.debug("Skipping active text chat context for voice: %s", tr_raw)
        else:
            chat_msgs = tr_raw.get("messages") or []
            if isinstance(chat_msgs, list) and chat_msgs:
                chat_title = str(tr_raw.get("title") or "Conversation").strip()
                chat_lines = [
                    "## Active Focused Text Chat (Read-Only Context)",
                    f"Active Conversation ID: `{target_chat_id}`",
                    f"Title: {chat_title}",
                    "Recent turns in this open text chat:",
                ]
                for msg in chat_msgs[-10:]:
                    if not isinstance(msg, dict):
                        continue
                    speaker = "User" if msg.get("role") == "user" else "Clea"
                    text = str(msg.get("text") or "").strip()
                    if not text:
                        tool_calls = msg.get("tool_calls") or []
                        if tool_calls:
                            names = [
                                str(tc.get("name", "tool"))
                                for tc in tool_calls
                                if isinstance(tc, dict)
                            ]
                            text = f"[Executed {', '.join(names)}]"
                    if text:
                        chat_lines.append(f"- **{speaker}:** {text}")
                if len(chat_lines) > 4:
                    parts.append("\n".join(chat_lines))

    return "\n\n".join(parts)


async def store_voice_transcript(
    *,
    call_id: str,
    entries: Sequence[dict[str, Any]],
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> bool:
    """Persist completed non-empty voice call turns chronologically via the daemon.

    Returns ``True`` if a non-empty transcript was persisted, or ``False`` if skipped
    (e.g. empty call with 0 spoken turns).
    """
    normalized = normalize_voice_transcript(entries)
    if not normalized:
        logger.debug("Skipping empty voice call transcript for call %s", call_id)
        return False

    req = VoiceEndCallRequest(
        params=VoiceEndCallParams(
            call_id=call_id,
            reason="transcript_sync",
            transcript=normalized,
        )
    )
    await _run_request(
        req,
        request_fn=request_fn,
        daemon_url=daemon_url,
        token=token,
        data_dir=data_dir,
    )
    return True


async def consolidate_voice_call(
    *,
    call_id: str,
    entries: Sequence[dict[str, Any]] | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> bool:
    """Trigger asynchronous call-end memory consolidation on the Clea daemon."""
    if entries is not None and not normalize_voice_transcript(entries):
        logger.debug("Skipping memory consolidation for empty voice call %s", call_id)
        return False

    req = VoiceEndCallRequest(
        params=VoiceEndCallParams(
            call_id=call_id,
            reason="consolidate",
            transcript=None,
        )
    )
    await _run_request(
        req,
        request_fn=request_fn,
        daemon_url=daemon_url,
        token=token,
        data_dir=data_dir,
    )
    return True


async def safe_load_voice_memory_context(
    *,
    loader: Callable[..., Awaitable[str]] = load_voice_memory_context,
    active_conversation_id: str | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> str | None:
    """Safely load voice memory context, returning None if unimplemented or failing."""
    extra = _filter_supported_kwargs(
        loader,
        {
            "active_conversation_id": active_conversation_id,
            "daemon_url": daemon_url,
            "token": token,
            "data_dir": data_dir,
            "request_fn": request_fn,
        },
    )
    try:
        return await loader(**extra)
    except NotImplementedError as exc:
        logger.warning(
            "Voice memory context hook is not implemented; proceeding with no memory excerpt: %s",
            exc,
        )
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed loading voice memory context; proceeding with no memory excerpt: %s",
            exc,
        )
        return None


async def resolve_voice_system_instruction(
    *,
    memory_context: str | None = None,
    memory_loader: Callable[..., Awaitable[str]] | None = load_voice_memory_context,
    active_conversation_id: str | None = None,
    focused_chat_available: bool | None = None,
    focused_chat_id: str | None = None,
    focused_chat_title: str | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> str:
    """Resolve the voice system instruction, safely falling back if memory is unready."""
    if memory_context is not None:
        return build_voice_system_instruction(
            memory_context=memory_context,
            focused_chat_available=focused_chat_available,
            focused_chat_id=focused_chat_id,
            focused_chat_title=focused_chat_title,
        )

    if memory_loader is None:
        return build_voice_system_instruction(
            focused_chat_available=focused_chat_available,
            focused_chat_id=focused_chat_id,
            focused_chat_title=focused_chat_title,
        )

    target_chat_id = (
        None if focused_chat_available is False else (active_conversation_id or focused_chat_id)
    )
    context = await safe_load_voice_memory_context(
        loader=memory_loader,
        active_conversation_id=target_chat_id,
        daemon_url=daemon_url,
        token=token,
        data_dir=data_dir,
        request_fn=request_fn,
    )
    return build_voice_system_instruction(
        memory_context=context,
        focused_chat_available=focused_chat_available,
        focused_chat_id=focused_chat_id,
        focused_chat_title=focused_chat_title,
    )


async def safe_store_voice_transcript(
    *,
    call_id: str,
    entries: Sequence[dict[str, Any]],
    handler: Callable[..., Awaitable[Any]] = store_voice_transcript,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> bool:
    """Persist transcript entries safely without failing or blocking call teardown."""
    extra = _filter_supported_kwargs(
        handler,
        {
            "daemon_url": daemon_url,
            "token": token,
            "data_dir": data_dir,
            "request_fn": request_fn,
        },
    )
    try:
        result = await handler(call_id=call_id, entries=entries, **extra)
        return True if result is None else bool(result)
    except NotImplementedError as exc:
        logger.warning(
            "Voice transcript hook not implemented for call %s; skipping persistence: %s",
            call_id,
            exc,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed storing voice transcript for call %s; skipping persistence: %s",
            call_id,
            exc,
        )
        return False


async def safe_consolidate_voice_call(
    *,
    call_id: str,
    entries: Sequence[dict[str, Any]] | None = None,
    handler: Callable[..., Awaitable[Any]] = consolidate_voice_call,
    daemon_url: str | None = None,
    token: str | None = None,
    data_dir: Path | None = None,
    request_fn: Callable[[BaseRequest], Awaitable[dict[str, Any]]] | None = None,
) -> bool:
    """Trigger call-end consolidation safely without failing or blocking call teardown."""
    extra = _filter_supported_kwargs(
        handler,
        {
            "entries": entries,
            "daemon_url": daemon_url,
            "token": token,
            "data_dir": data_dir,
            "request_fn": request_fn,
        },
    )
    try:
        result = await handler(call_id=call_id, **extra)
        return True if result is None else bool(result)
    except NotImplementedError as exc:
        logger.warning(
            "Voice consolidation hook not implemented for call %s; skipping: %s",
            call_id,
            exc,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed consolidating voice call %s; skipping consolidation: %s",
            call_id,
            exc,
        )
        return False


def index_voice_call_episode(
    *,
    db_or_store: Any,
    call_id: str,
    entries: Sequence[dict[str, Any]],
    title: str | None = None,
    summary: str | None = None,
    topics: str | None = None,
) -> dict[str, Any] | None:
    """Index a completed voice call transcript into Tier 2 episodic SQLite FTS5 storage."""
    clean_call_id = (call_id or "").strip()
    if (
        not clean_call_id
        or clean_call_id.lower() == _VOICE_COMPANION_SESSION_ID
        or db_or_store is None
    ):
        return None

    normalized = normalize_voice_transcript(entries)
    if not normalized:
        return None

    resolved_title = (title or "").strip()
    resolved_summary = (summary or "").strip()
    resolved_topics = (topics or "").strip()
    if not (resolved_title and resolved_summary and resolved_topics):
        three_tier = importlib.import_module("clea.memory.three_tier")
        default_title, default_summary, default_topics = (
            three_tier.build_extractive_session_summary(
                normalized,
                fallback_title=resolved_title,
            )
        )
        resolved_title = resolved_title or default_title
        resolved_summary = resolved_summary or default_summary
        resolved_topics = resolved_topics or default_topics

    kwargs = {
        "session_id": clean_call_id,
        "surface": "voice",
        "started_at": normalized[0]["timestamp"],
        "ended_at": normalized[-1]["timestamp"],
        "title": resolved_title,
        "summary": resolved_summary,
        "topics": resolved_topics,
    }
    upsert_fn = getattr(db_or_store, "upsert_episodic_session", None)
    if callable(upsert_fn):
        return upsert_fn(**kwargs)  # type: ignore[no-any-return]
    index_fn = getattr(db_or_store, "index_episodic_session", None)
    if callable(index_fn):
        return index_fn(**kwargs)  # type: ignore[no-any-return]
    raise TypeError("db_or_store must expose upsert_episodic_session or index_episodic_session.")
