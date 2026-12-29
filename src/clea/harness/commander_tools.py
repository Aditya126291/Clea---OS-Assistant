"""Policy-checked Commander orchestration tools for Clea's Harness voice/chat assistant.

Exposes four tools registered into ``ToolRegistry`` so Clea (via Chat or Voice
delegation in Panel 3) can spawn, message/steer, inspect, and stop headless
Harness CLI agents through ``HarnessEngine`` while honoring ``ToolPolicyMetadata``,
``RiskLevel``, ``HookPipeline``, protected-path guards, and secret redaction.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from clea.core.policy import ToolPolicyMetadata, is_protected_path
from clea.core.protocol import (
    HarnessAttachment,
    HarnessRunCreateParams,
)
from clea.harness.output_hub import extract_line_aligned_tail
from clea.tools.registry import RiskLevel, ToolRegistry, _sanitize_audit_string

if TYPE_CHECKING:
    from clea.harness.engine import HarnessEngine

_VALID_ADAPTERS: tuple[str, ...] = (
    "clea_local",
    "antigravity",
    "antigravity_ssh",
    "claude_code",
    "codex",
    "gemini_cli",
    "opencode",
)
_ADAPTER_ALIASES: dict[str, str] = {
    "agy": "antigravity",
    "antigravity-ssh": "antigravity_ssh",
    "agy_ssh": "antigravity_ssh",
    "claude": "claude_code",
    "gemini": "gemini_cli",
}
_VALID_PERMISSION_MODES: tuple[str, ...] = (
    "supervised",
    "auto_workspace_edits",
    "auto_safe",
    "full_access",
)
_VALID_MODEL_ROUTES: tuple[str, ...] = ("auto", "local_only", "cloud")
_VALID_INTERACTION_MODES: tuple[str, ...] = ("plan", "execute")

_MAX_ITEM_TEXT_CHARS = 2_000
_MAX_LIVE_OUTPUT_BYTES = 4 * 1024

_ATTACHMENT_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "Filename of the attached file (e.g. 'README.md').",
        },
        "path": {
            "type": "string",
            "description": "Optional local filesystem path to the attached file.",
        },
        "mime_type": {
            "type": "string",
            "description": "MIME type of the attachment (defaults to 'text/plain').",
        },
        "size_bytes": {
            "type": "integer",
            "description": "File size in bytes.",
        },
        "content_preview": {
            "type": "string",
            "description": "Optional bounded UTF-8 text preview (max 16000 chars).",
        },
    },
    "required": ["name"],
    "additionalProperties": False,
}


def _extract_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_attachments(
    raw_attachments: list[dict[str, Any]] | list[HarnessAttachment] | None,
) -> tuple[list[HarnessAttachment], str | None]:
    """Validate, check protected paths, and redact secrets in attachment metadata."""
    if not raw_attachments:
        return ([], None)
    if not isinstance(raw_attachments, list):
        return ([], "attachments must be a list of attachment objects.")

    parsed: list[HarnessAttachment] = []
    for item in raw_attachments:
        if isinstance(item, HarnessAttachment):
            raw_dict = item.model_dump()
        elif isinstance(item, dict):
            raw_dict = dict(item)
        else:
            continue

        name = _sanitize_audit_string(str(raw_dict.get("name") or "").strip())
        if not name:
            continue

        raw_path = raw_dict.get("path")
        path_val: str | None = None
        if isinstance(raw_path, str) and raw_path.strip():
            stripped_path = raw_path.strip()
            if is_protected_path(stripped_path):
                return (
                    [],
                    f"Blocked attachment targeting protected secret or runtime-state path "
                    f"'{name}'.",
                )
            path_val = _sanitize_audit_string(stripped_path)

        raw_mime = raw_dict.get("mime_type") or raw_dict.get("mimeType") or "text/plain"
        mime_type = str(raw_mime).strip() or "text/plain"

        raw_size = raw_dict.get("size_bytes")
        if raw_size is None:
            raw_size = raw_dict.get("sizeBytes")
        try:
            size_bytes = max(0, int(raw_size or 0))
        except (TypeError, ValueError):
            size_bytes = 0

        raw_preview = raw_dict.get("content_preview")
        if raw_preview is None and "contentPreview" in raw_dict:
            raw_preview = raw_dict.get("contentPreview")
        preview_val = (
            _sanitize_audit_string(str(raw_preview))[:16000]
            if isinstance(raw_preview, str)
            else None
        )

        parsed.append(
            HarnessAttachment(
                name=name[:500],
                path=path_val,
                mime_type=mime_type,
                size_bytes=size_bytes,
                content_preview=preview_val,
            )
        )
    return (parsed, None)


def _supports_keyword_arg(fn: Any, param_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == param_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _collect_live_output_by_item(
    harness_engine: HarnessEngine,
    run_id: str,
    item_ids: list[str],
) -> dict[str, str]:
    """Collect bounded, redacted active command output from ``output_hub``."""
    hub = getattr(harness_engine, "output_hub", None)
    if hub is None:
        return {}

    collected: dict[str, str] = {}
    seen_ids: set[str] = set()

    get_text = getattr(hub, "get_text", None)
    if callable(get_text):
        for iid in item_ids:
            seen_ids.add(iid)
            raw = get_text(run_id, iid)
            if isinstance(raw, str) and raw:
                tail, _ = extract_line_aligned_tail(
                    _sanitize_audit_string(raw),
                    max_bytes=_MAX_LIVE_OUTPUT_BYTES,
                )
                if tail:
                    collected[iid] = tail

    # Also surface any live command buffer for this run not yet persisted as an item.
    buffers = getattr(hub, "_buffers", None)
    lock = getattr(hub, "_lock", None)
    if isinstance(buffers, dict) and callable(get_text):
        extra_item_ids: list[str] = []
        if lock is not None:
            with lock:
                for buf_run_id, buf_item_id in list(buffers.keys()):
                    if buf_run_id == run_id and buf_item_id not in seen_ids:
                        extra_item_ids.append(str(buf_item_id))
        else:
            for buf_run_id, buf_item_id in list(buffers.keys()):
                if buf_run_id == run_id and buf_item_id not in seen_ids:
                    extra_item_ids.append(str(buf_item_id))
        for iid in extra_item_ids:
            raw = get_text(run_id, iid)
            if isinstance(raw, str) and raw:
                tail, _ = extract_line_aligned_tail(
                    _sanitize_audit_string(raw),
                    max_bytes=_MAX_LIVE_OUTPUT_BYTES,
                )
                if tail:
                    collected[iid] = tail

    return collected


def _lookup_run_row(harness_engine: HarnessEngine, run_id: str) -> dict[str, Any] | None:
    store = getattr(harness_engine, "store", None)
    get_run = getattr(store, "get_run", None)
    if callable(get_run):
        try:
            row = get_run(run_id)
            if isinstance(row, dict):
                return row
        except Exception:
            pass
    return None


def _lookup_run_title(harness_engine: HarnessEngine, run_id: str) -> str:
    row = _lookup_run_row(harness_engine, run_id)
    if row is not None and row.get("title"):
        return _sanitize_audit_string(str(row["title"]))
    return ""


def register_harness_commander_tools(
    registry: ToolRegistry,
    harness_engine: HarnessEngine,
) -> None:
    """Register the 4 Harness Commander orchestration tools into *registry* idempotently."""

    async def _spawn_agent_handler(
        goal: str,
        title: str | None = None,
        adapter: str = "clea_local",
        workspace_path: str | None = None,
        ssh_host: str | None = None,
        remote_path: str | None = None,
        permission_mode: str = "supervised",
        model_route: str = "auto",
        interaction_mode: str = "execute",
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_goal = (goal or "").strip()
        if not clean_goal:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": "clea_local",
                "status": "error",
                "workspace_path": workspace_path,
                "summary": "",
                "error": "Goal must not be empty.",
            }

        raw_adapter = (adapter or "clea_local").strip().lower() or "clea_local"
        clean_adapter = _ADAPTER_ALIASES.get(raw_adapter, raw_adapter)
        if clean_adapter not in _VALID_ADAPTERS:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": clean_adapter,
                "status": "error",
                "workspace_path": workspace_path,
                "summary": "",
                "error": (
                    f"Unsupported adapter '{clean_adapter}'. "
                    f"Choose one of: {', '.join(_VALID_ADAPTERS)}."
                ),
            }

        clean_perm = (permission_mode or "supervised").strip() or "supervised"
        if clean_perm not in _VALID_PERMISSION_MODES:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": clean_adapter,
                "status": "error",
                "workspace_path": workspace_path,
                "summary": "",
                "error": (
                    f"Unsupported permission_mode '{clean_perm}'. "
                    f"Choose one of: {', '.join(_VALID_PERMISSION_MODES)}."
                ),
            }

        clean_route = (model_route or "auto").strip() or "auto"
        if clean_route not in _VALID_MODEL_ROUTES:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": clean_adapter,
                "status": "error",
                "workspace_path": workspace_path,
                "summary": "",
                "error": (
                    f"Unsupported model_route '{clean_route}'. "
                    f"Choose one of: {', '.join(_VALID_MODEL_ROUTES)}."
                ),
            }

        clean_imode = (interaction_mode or "execute").strip() or "execute"
        if clean_imode not in _VALID_INTERACTION_MODES:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": clean_adapter,
                "status": "error",
                "workspace_path": workspace_path,
                "summary": "",
                "error": (
                    f"Unsupported interaction_mode '{clean_imode}'. "
                    f"Choose one of: {', '.join(_VALID_INTERACTION_MODES)}."
                ),
            }

        clean_ssh_host = (
            ssh_host.strip() if isinstance(ssh_host, str) and ssh_host.strip() else None
        )
        clean_remote_path = (
            remote_path.strip() if isinstance(remote_path, str) and remote_path.strip() else None
        )
        clean_workspace: str | None = None
        if isinstance(workspace_path, str) and workspace_path.strip():
            clean_workspace = workspace_path.strip()
            if not clean_workspace.lower().startswith("ssh://") and is_protected_path(
                clean_workspace
            ):
                return {
                    "ok": False,
                    "run_id": "",
                    "title": "",
                    "adapter": clean_adapter,
                    "status": "error",
                    "workspace_path": None,
                    "summary": "",
                    "error": (
                        "Blocked workspace_path targeting protected secret or runtime-state "
                        "location."
                    ),
                }

        parsed_attachments, att_error = _normalize_attachments(attachments)
        if att_error is not None:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": clean_adapter,
                "status": "error",
                "workspace_path": clean_workspace,
                "summary": "",
                "error": att_error,
            }

        clean_title = (
            _sanitize_audit_string(title.strip())[:200]
            if isinstance(title, str) and title.strip()
            else None
        )

        # Pre-flight adapter availability check for external CLI adapters.
        if clean_adapter != "clea_local":
            list_adapters_fn = getattr(harness_engine, "list_adapters", None)
            if callable(list_adapters_fn):
                try:
                    adapter_infos = list(list_adapters_fn() or [])
                except Exception:
                    adapter_infos = []
                available_adapters = [
                    str(_extract_attr(a, "adapter", "") or "").strip()
                    for a in adapter_infos
                    if bool(_extract_attr(a, "available", False))
                    and str(_extract_attr(a, "adapter", "") or "").strip()
                ]
                for info in adapter_infos:
                    info_id = str(_extract_attr(info, "adapter", "") or "").strip()
                    if info_id == clean_adapter and not bool(
                        _extract_attr(info, "available", True)
                    ):
                        alt_str = (
                            f" Available healthy adapters: {', '.join(available_adapters)}."
                            if available_adapters
                            else " No alternative adapters are currently available."
                        )
                        return {
                            "ok": False,
                            "recoverable": bool(available_adapters),
                            "run_id": "",
                            "title": clean_title or "",
                            "adapter": clean_adapter,
                            "available_adapters": available_adapters,
                            "status": "adapter_unavailable",
                            "error": "adapter_unavailable",
                            "reason": "adapter_unavailable",
                            "summary": "",
                            "message": (
                                f"Adapter '{clean_adapter}' is unavailable on this machine."
                                f"{alt_str} Pivot to a healthy adapter or a direct tool instead "
                                "of retrying the same unavailable adapter."
                            ),
                        }

        params = HarnessRunCreateParams(
            goal=_sanitize_audit_string(clean_goal)[:4000],
            title=clean_title,
            workspace_path=clean_workspace,
            ssh_host=clean_ssh_host,
            remote_path=clean_remote_path,
            adapter=clean_adapter,  # type: ignore[arg-type]
            attachments=parsed_attachments,
            interaction_mode=clean_imode,  # type: ignore[arg-type]
            permission_mode=clean_perm,  # type: ignore[arg-type]
            model_route=clean_route,  # type: ignore[arg-type]
        )

        try:
            run = await harness_engine.create_run(params)
        except Exception as exc:
            return {
                "ok": False,
                "run_id": "",
                "title": clean_title or "",
                "adapter": clean_adapter,
                "status": "failed",
                "workspace_path": clean_workspace,
                "summary": "",
                "error": _sanitize_audit_string(str(exc) or type(exc).__name__),
            }

        return {
            "ok": True,
            "run_id": str(_extract_attr(run, "run_id", "")),
            "title": _sanitize_audit_string(str(_extract_attr(run, "title", ""))),
            "adapter": str(_extract_attr(run, "adapter", clean_adapter)),
            "status": str(_extract_attr(run, "status", "running")),
            "workspace_path": _extract_attr(run, "workspace_path", clean_workspace),
            "summary": _sanitize_audit_string(str(_extract_attr(run, "summary", ""))),
        }

    async def _message_agent_handler(
        run_id: str,
        message: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rid = (run_id or "").strip()
        clean_msg = (message or "").strip()
        if not rid:
            return {
                "ok": False,
                "run_id": "",
                "accepted": False,
                "message": "run_id must not be empty.",
                "title": "",
            }
        if not clean_msg:
            return {
                "ok": False,
                "run_id": rid,
                "accepted": False,
                "message": "Message must not be empty.",
                "title": _lookup_run_title(harness_engine, rid),
            }

        parsed_attachments, att_error = _normalize_attachments(attachments)
        if att_error is not None:
            return {
                "ok": False,
                "run_id": rid,
                "accepted": False,
                "message": att_error,
                "title": _lookup_run_title(harness_engine, rid),
            }

        safe_msg = _sanitize_audit_string(clean_msg)[:2000]
        try:
            if _supports_keyword_arg(harness_engine.steer_run, "attachments"):
                raw_res = await harness_engine.steer_run(
                    rid,
                    safe_msg,
                    attachments=parsed_attachments,  # type: ignore[call-arg]
                )
            else:
                raw_res = await harness_engine.steer_run(rid, safe_msg)
        except Exception as exc:
            return {
                "ok": False,
                "run_id": rid,
                "accepted": False,
                "message": _sanitize_audit_string(str(exc) or type(exc).__name__),
                "title": _lookup_run_title(harness_engine, rid),
            }

        result_dict = raw_res if isinstance(raw_res, dict) else {}
        accepted = bool(result_dict.get("accepted", False))
        ok = bool(result_dict.get("ok", False))
        msg = _sanitize_audit_string(str(result_dict.get("message") or ""))
        run_row = _lookup_run_row(harness_engine, rid)
        title = _sanitize_audit_string(
            str(result_dict.get("title") or "")
            or (str(run_row["title"]) if run_row and run_row.get("title") else "")
        )
        if not accepted and run_row is not None:
            run_status = str(run_row.get("status") or "")
            run_adapter = str(run_row.get("adapter") or "clea_local")
            if run_adapter == "clea_local" and run_status in {"succeeded", "failed", "cancelled"}:
                err_hint = _sanitize_audit_string(
                    str(run_row.get("error") or run_row.get("summary") or "")
                )
                detail = f" ({err_hint})" if err_hint else ""
                msg = (
                    f"Harness run '{rid}' is already in terminal status '{run_status}'{detail}. "
                    "Do not retry harness_message_agent on a finished clea_local run; inspect it "
                    "with harness_read_agent or spawn a new agent instead."
                )
        return {
            "ok": ok,
            "run_id": str(result_dict.get("run_id") or rid),
            "accepted": accepted,
            "message": msg,
            "title": title,
        }

    def _read_agent_handler(
        run_id: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        rid = (run_id or "").strip()
        if not rid:
            return {
                "ok": False,
                "run_id": "",
                "title": "",
                "adapter": None,
                "status": "error",
                "workspace_path": None,
                "summary": "",
                "error": "run_id must not be empty.",
                "recent_items": [],
            }

        try:
            clamped_limit = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            clamped_limit = 10

        snap = harness_engine.run_snapshot(rid, limit=clamped_limit)
        if snap is None:
            return {
                "ok": False,
                "run_id": rid,
                "title": "",
                "adapter": None,
                "status": "not_found",
                "workspace_path": None,
                "summary": "",
                "error": f"No Harness agent found with run_id '{rid}'.",
                "recent_items": [],
            }

        run = _extract_attr(snap, "run")
        items = list(_extract_attr(snap, "items", []) or [])[-clamped_limit:]
        item_ids = [str(_extract_attr(item, "item_id", "")) for item in items if item is not None]
        live_outputs = _collect_live_output_by_item(harness_engine, rid, item_ids)

        recent_items: list[dict[str, Any]] = []
        included_ids: set[str] = set()
        for item in items:
            iid = str(_extract_attr(item, "item_id", ""))
            included_ids.add(iid)
            raw_text = str(_extract_attr(item, "text", "") or "")
            safe_text = _sanitize_audit_string(raw_text)
            if len(safe_text) > _MAX_ITEM_TEXT_CHARS:
                safe_text = safe_text[-_MAX_ITEM_TEXT_CHARS:]
            entry: dict[str, Any] = {
                "item_id": iid,
                "kind": str(_extract_attr(item, "kind", "")),
                "seq": int(_extract_attr(item, "seq", 0) or 0),
                "status": str(_extract_attr(item, "status", "completed")),
                "title": _sanitize_audit_string(str(_extract_attr(item, "title", "") or "")),
                "text": safe_text,
                "tool": _extract_attr(item, "tool", None),
                "updated_at": str(_extract_attr(item, "updated_at", "") or ""),
            }
            if iid in live_outputs:
                entry["live_output"] = live_outputs[iid]
            recent_items.append(entry)

        # Include any active live command output whose item_id is not yet in snap.items.
        for live_iid, live_tail in live_outputs.items():
            if live_iid not in included_ids:
                recent_items.append(
                    {
                        "item_id": live_iid,
                        "kind": "command",
                        "seq": 0,
                        "status": "running",
                        "title": "Live command output",
                        "text": live_tail,
                        "tool": None,
                        "updated_at": "",
                    }
                )

        raw_error = _extract_attr(run, "error", None)
        return {
            "ok": True,
            "run_id": str(_extract_attr(run, "run_id", rid)),
            "title": _sanitize_audit_string(str(_extract_attr(run, "title", ""))),
            "adapter": str(_extract_attr(run, "adapter", "clea_local")),
            "status": str(_extract_attr(run, "status", "")),
            "workspace_path": _extract_attr(run, "workspace_path", None),
            "summary": _sanitize_audit_string(str(_extract_attr(run, "summary", ""))),
            "error": _sanitize_audit_string(str(raw_error)) if raw_error is not None else None,
            "recent_items": recent_items,
        }

    async def _stop_agent_handler(
        run_id: str,
        reason: str = "commander_stopped",
    ) -> dict[str, Any]:
        rid = (run_id or "").strip()
        if not rid:
            return {
                "ok": False,
                "run_id": "",
                "cancelled": False,
                "status": "error",
                "message": "run_id must not be empty.",
            }

        clean_reason = _sanitize_audit_string((reason or "commander_stopped").strip())[:200]
        if not clean_reason:
            clean_reason = "commander_stopped"

        try:
            raw_res = await harness_engine.cancel_run(rid, reason=clean_reason)
        except Exception as exc:
            return {
                "ok": False,
                "run_id": rid,
                "cancelled": False,
                "status": "error",
                "message": _sanitize_audit_string(str(exc) or type(exc).__name__),
            }

        result_dict = raw_res if isinstance(raw_res, dict) else {}
        return {
            "ok": bool(result_dict.get("ok", False)),
            "run_id": str(result_dict.get("run_id") or rid),
            "cancelled": bool(result_dict.get("cancelled", False)),
            "status": str(result_dict.get("status") or ""),
            "message": _sanitize_audit_string(str(result_dict.get("message") or "")),
        }

    tools_spec: list[tuple[str, str, dict[str, Any], RiskLevel, bool, ToolPolicyMetadata, Any]] = [
        (
            "harness_spawn_agent",
            (
                "Spawn a headless Harness CLI or local Clea agent tile for a coding or "
                "workspace goal, optionally targeting a workspace directory (or SSH URI / "
                "ssh_host + remote_path), CLI adapter ('clea_local', 'antigravity', "
                "'antigravity_ssh', 'claude_code', 'codex', 'gemini_cli', 'opencode'), and "
                "file attachments."
            ),
            {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "The task or prompt for the spawned agent to execute.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional short human-readable title for the agent card.",
                    },
                    "adapter": {
                        "type": "string",
                        "enum": list(_VALID_ADAPTERS),
                        "default": "clea_local",
                        "description": (
                            "CLI backend adapter: 'clea_local', 'antigravity', "
                            "'antigravity_ssh', 'claude_code', 'codex', 'gemini_cli', "
                            "or 'opencode' (aliases: 'agy', 'agy_ssh', 'claude', 'gemini')."
                        ),
                    },
                    "workspace_path": {
                        "type": "string",
                        "description": (
                            "Optional local repository/folder path or ssh://<host>/<path> URI "
                            "for the agent."
                        ),
                    },
                    "ssh_host": {
                        "type": "string",
                        "description": (
                            "Optional SSH host alias from ~/.ssh/config for remote "
                            "'antigravity_ssh' runs."
                        ),
                    },
                    "remote_path": {
                        "type": "string",
                        "description": (
                            "Optional remote POSIX workspace path for 'antigravity_ssh' runs."
                        ),
                    },
                    "permission_mode": {
                        "type": "string",
                        "enum": list(_VALID_PERMISSION_MODES),
                        "default": "supervised",
                        "description": "Permission mode for the spawned agent.",
                    },
                    "model_route": {
                        "type": "string",
                        "enum": list(_VALID_MODEL_ROUTES),
                        "default": "auto",
                        "description": "Model routing preference ('auto', 'local_only', 'cloud').",
                    },
                    "interaction_mode": {
                        "type": "string",
                        "enum": list(_VALID_INTERACTION_MODES),
                        "default": "execute",
                        "description": "Interaction mode ('execute' or 'plan').",
                    },
                    "attachments": {
                        "type": "array",
                        "items": _ATTACHMENT_ITEM_SCHEMA,
                        "description": "Optional file attachments to pass to the spawned agent.",
                    },
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
            RiskLevel.REVERSIBLE,
            True,
            ToolPolicyMetadata(
                category="os",
                capability_group="core",
                effect="os_mutate",
                parallel_safe=False,
                expected_verification_scope="dispatch_only",
                compact_description="Spawn a headless Harness CLI or local agent for a goal.",
            ),
            _spawn_agent_handler,
        ),
        (
            "harness_message_agent",
            (
                "Send a follow-up prompt or mid-flight steering instruction (with optional "
                "file attachments) to an active, paused, or resumable Harness agent tile "
                "by run_id."
            ),
            {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The target Harness agent run_id.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Follow-up prompt or steering instruction for the agent.",
                    },
                    "attachments": {
                        "type": "array",
                        "items": _ATTACHMENT_ITEM_SCHEMA,
                        "description": "Optional file attachments to include with the message.",
                    },
                },
                "required": ["run_id", "message"],
                "additionalProperties": False,
            },
            RiskLevel.REVERSIBLE,
            True,
            ToolPolicyMetadata(
                category="os",
                capability_group="core",
                effect="os_mutate",
                parallel_safe=False,
                expected_verification_scope="dispatch_only",
                compact_description=(
                    "Send a follow-up prompt or steering message to a Harness agent."
                ),
            ),
            _message_agent_handler,
        ),
        (
            "harness_read_agent",
            (
                "Inspect a Harness agent's current status, CLI adapter, workspace path, "
                "summary, recent timeline items, and any active live command output."
            ),
            {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The target Harness agent run_id to inspect.",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Maximum number of recent timeline items to return.",
                    },
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
            RiskLevel.READ_ONLY,
            False,
            ToolPolicyMetadata(
                category="os",
                capability_group="core",
                effect="read_only",
                parallel_safe=True,
                expected_verification_scope="dispatch_only",
                compact_description="Read a Harness agent's status, recent items, and live output.",
            ),
            _read_agent_handler,
        ),
        (
            "harness_stop_agent",
            "Stop or cancel an active Harness agent cleanly by run_id.",
            {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The target Harness agent run_id to stop.",
                    },
                    "reason": {
                        "type": "string",
                        "default": "commander_stopped",
                        "description": "Optional short reason recorded for the cancellation.",
                    },
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
            RiskLevel.REVERSIBLE,
            True,
            ToolPolicyMetadata(
                category="os",
                capability_group="core",
                effect="os_mutate",
                parallel_safe=False,
                expected_verification_scope="dispatch_only",
                compact_description="Stop or cancel an active Harness agent run by run_id.",
            ),
            _stop_agent_handler,
        ),
    ]

    for name, desc, schema, risk_level, auto_approve, policy, handler in tools_spec:
        try:
            registry.get(name)
        except KeyError:
            registry.register(
                name=name,
                description=desc,
                input_schema=schema,
                risk_level=risk_level,
                auto_approve=auto_approve,
                policy=policy,
                handler=handler,
            )
