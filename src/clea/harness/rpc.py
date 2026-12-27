"""Typed RPC dispatch handlers for all ``harness.*`` methods extracted from ``daemon.py``."""

from __future__ import annotations

from typing import Any

from clea.core.protocol import (
    METHOD_RESULTS,
    HarnessAdaptersListResult,
    HarnessCheckpointDiffResult,
    HarnessCheckpointRollbackResult,
    HarnessProjectAddResult,
    HarnessProjectRemoveResult,
    HarnessProjectsListResult,
    HarnessRunApproveResult,
    HarnessRunCancelResult,
    HarnessRunCreateResult,
    HarnessRunDeleteResult,
    HarnessRunsClearResult,
    HarnessRunSetModeResult,
    HarnessRunSteerResult,
)

HARNESS_READONLY_METHODS: frozenset[str] = frozenset(
    {
        "harness.shell_snapshot",
        "harness.run_snapshot",
        "harness.run_history_page",
        "harness.checkpoint_diff",
        "harness.projects_list",
        "harness.adapters_list",
    }
)

HARNESS_METHODS: frozenset[str] = HARNESS_READONLY_METHODS | frozenset(
    {
        "harness.run_create",
        "harness.run_steer",
        "harness.run_cancel",
        "harness.run_delete",
        "harness.runs_clear",
        "harness.run_set_mode",
        "harness.run_approve",
        "harness.checkpoint_rollback",
        "harness.project_add",
        "harness.project_remove",
    }
)


async def _handle_shell_snapshot(daemon: Any, conn: Any, req: Any) -> None:
    result = daemon.harness_engine.shell_snapshot(limit=req.params.limit)
    await daemon._respond(conn.ws, req, result)


async def _handle_run_snapshot(daemon: Any, conn: Any, req: Any) -> None:
    result = daemon.harness_engine.run_snapshot(
        req.params.run_id,
        limit=req.params.limit,
    )
    if result is None:
        await daemon._respond(
            conn.ws,
            req,
            error=f"Harness run '{req.params.run_id}' not found.",
        )
        return
    await daemon._respond(conn.ws, req, result)


async def _handle_run_history_page(daemon: Any, conn: Any, req: Any) -> None:
    result = daemon.harness_engine.run_history_page(
        req.params.run_id,
        before_seq=req.params.before_seq,
        limit=req.params.limit,
    )
    if result is None:
        await daemon._respond(
            conn.ws,
            req,
            error=f"Harness run '{req.params.run_id}' not found.",
        )
        return
    await daemon._respond(conn.ws, req, result)


async def _handle_run_create(daemon: Any, conn: Any, req: Any) -> None:
    run = await daemon.harness_engine.create_run(req.params)
    daemon._audit_log(
        "harness_run_create",
        run_id=run.run_id,
        adapter=run.adapter,
        interaction_mode=run.interaction_mode,
        permission_mode=run.permission_mode,
        model_route=run.model_route,
        provider_route=run.provider_route,
        max_steps=run.max_steps,
    )
    await daemon._respond(conn.ws, req, HarnessRunCreateResult(run=run))


async def _handle_run_steer(daemon: Any, conn: Any, req: Any) -> None:
    out = await daemon.harness_engine.steer_run(
        req.params.run_id,
        req.params.instruction,
        attachments=req.params.attachments,
    )
    daemon._audit_log(
        "harness_run_steer",
        run_id=req.params.run_id,
        accepted=bool(out.get("accepted")),
        attachment_count=len(req.params.attachments or []),
    )
    await daemon._respond(conn.ws, req, HarnessRunSteerResult.model_validate(out))


async def _handle_run_cancel(daemon: Any, conn: Any, req: Any) -> None:
    out = await daemon.harness_engine.cancel_run(
        req.params.run_id,
        reason=req.params.reason,
    )
    daemon._audit_log(
        "harness_run_cancel",
        run_id=req.params.run_id,
        cancelled=bool(out.get("cancelled")),
        reason=req.params.reason,
    )
    await daemon._respond(conn.ws, req, HarnessRunCancelResult.model_validate(out))


async def _handle_run_delete(daemon: Any, conn: Any, req: Any) -> None:
    out = await daemon.harness_engine.delete_run(req.params.run_id)
    daemon._audit_log(
        "harness_run_delete",
        run_id=req.params.run_id,
        deleted=bool(out.get("deleted")),
    )
    result_model = METHOD_RESULTS.get("harness.run_delete", HarnessRunDeleteResult)
    await daemon._respond(conn.ws, req, result_model.model_validate(out))


async def _handle_runs_clear(daemon: Any, conn: Any, req: Any) -> None:
    out = await daemon.harness_engine.clear_runs(
        include_active=bool(req.params.include_active),
    )
    daemon._audit_log(
        "harness_runs_clear",
        include_active=bool(req.params.include_active),
        deleted_count=int(out.get("deleted_count", 0)),
    )
    result_model = METHOD_RESULTS.get("harness.runs_clear", HarnessRunsClearResult)
    await daemon._respond(conn.ws, req, result_model.model_validate(out))


async def _handle_run_set_mode(daemon: Any, conn: Any, req: Any) -> None:
    run = await daemon.harness_engine.set_mode(
        req.params.run_id,
        interaction_mode=req.params.interaction_mode,
        permission_mode=req.params.permission_mode,
        model_route=req.params.model_route,
    )
    if run is None:
        await daemon._respond(
            conn.ws,
            req,
            error=f"Harness run '{req.params.run_id}' not found.",
        )
        return
    daemon._audit_log(
        "harness_run_set_mode",
        run_id=run.run_id,
        interaction_mode=run.interaction_mode,
        permission_mode=run.permission_mode,
        model_route=run.model_route,
        status=run.status,
    )
    await daemon._respond(conn.ws, req, HarnessRunSetModeResult(run=run))


async def _handle_run_approve(daemon: Any, conn: Any, req: Any) -> None:
    out = await daemon.harness_engine.resolve_approval(
        req.params.run_id,
        req.params.approval_id,
        req.params.decision,
        scope=req.params.scope,
    )
    if not out.get("resolved"):
        await daemon._respond(
            conn.ws,
            req,
            error=str(out.get("error") or "Unknown or already resolved approval."),
        )
        return
    daemon._audit_log(
        "harness_run_approve",
        run_id=req.params.run_id,
        approval_id=req.params.approval_id,
        decision=req.params.decision,
        scope=req.params.scope,
    )
    result_model = METHOD_RESULTS.get("harness.run_approve", HarnessRunApproveResult)
    await daemon._respond(
        conn.ws,
        req,
        result_model(
            ok=True,
            run_id=req.params.run_id,
            approval_id=req.params.approval_id,
            decision=req.params.decision,
            scope=out.get("scope", req.params.scope),
            resolved=True,
        ),
    )


async def _handle_checkpoint_diff(daemon: Any, conn: Any, req: Any) -> None:
    result = await daemon.harness_engine.get_checkpoint_diff(
        req.params.run_id,
        checkpoint_id=req.params.checkpoint_id,
        max_lines=req.params.max_lines,
    )
    if not result.ok:
        await daemon._respond(
            conn.ws,
            req,
            error=result.error or "Failed to load checkpoint diff.",
        )
        return
    result_model = METHOD_RESULTS.get("harness.checkpoint_diff", HarnessCheckpointDiffResult)
    await daemon._respond(conn.ws, req, result_model.model_validate(result.model_dump()))


async def _handle_checkpoint_rollback(daemon: Any, conn: Any, req: Any) -> None:
    result = await daemon.harness_engine.rollback_checkpoint(
        req.params.run_id,
        req.params.checkpoint_id,
        confirm=req.params.confirm,
        expected_current_ref=req.params.expected_current_ref,
    )
    daemon._audit_log(
        "harness_checkpoint_rollback",
        run_id=req.params.run_id,
        checkpoint_id=req.params.checkpoint_id,
        confirm=bool(req.params.confirm),
        ok=bool(result.ok),
        rolled_back=bool(result.rolled_back),
        file_count=len(result.restored_files),
    )
    result_model = METHOD_RESULTS.get(
        "harness.checkpoint_rollback",
        HarnessCheckpointRollbackResult,
    )
    await daemon._respond(conn.ws, req, result_model.model_validate(result.model_dump()))


async def _handle_projects_list(daemon: Any, conn: Any, req: Any) -> None:
    projects = daemon.harness_engine.list_projects()
    result_model = METHOD_RESULTS.get("harness.projects_list", HarnessProjectsListResult)
    await daemon._respond(conn.ws, req, result_model(ok=True, projects=projects))


async def _handle_project_add(daemon: Any, conn: Any, req: Any) -> None:
    try:
        project = daemon.harness_engine.add_project(
            req.params.path,
            name=req.params.name,
        )
    except ValueError as exc:
        await daemon._respond(conn.ws, req, error=str(exc))
        return
    daemon._audit_log(
        "harness_project_add",
        project_id=project.project_id,
        name=project.name,
    )
    result_model = METHOD_RESULTS.get("harness.project_add", HarnessProjectAddResult)
    await daemon._respond(conn.ws, req, result_model(ok=True, project=project))


async def _handle_project_remove(daemon: Any, conn: Any, req: Any) -> None:
    removed = daemon.harness_engine.remove_project(req.params.project_id)
    daemon._audit_log(
        "harness_project_remove",
        project_id=req.params.project_id,
        removed=removed,
    )
    result_model = METHOD_RESULTS.get("harness.project_remove", HarnessProjectRemoveResult)
    await daemon._respond(
        conn.ws,
        req,
        result_model(ok=True, project_id=req.params.project_id, removed=removed),
    )


async def _handle_adapters_list(daemon: Any, conn: Any, req: Any) -> None:
    adapters = daemon.harness_engine.list_adapters()
    result_model = METHOD_RESULTS.get("harness.adapters_list", HarnessAdaptersListResult)
    await daemon._respond(conn.ws, req, result_model(ok=True, adapters=adapters))


_HANDLERS = {
    "harness.shell_snapshot": _handle_shell_snapshot,
    "harness.run_snapshot": _handle_run_snapshot,
    "harness.run_history_page": _handle_run_history_page,
    "harness.run_create": _handle_run_create,
    "harness.run_steer": _handle_run_steer,
    "harness.run_cancel": _handle_run_cancel,
    "harness.run_delete": _handle_run_delete,
    "harness.runs_clear": _handle_runs_clear,
    "harness.run_set_mode": _handle_run_set_mode,
    "harness.run_approve": _handle_run_approve,
    "harness.checkpoint_diff": _handle_checkpoint_diff,
    "harness.checkpoint_rollback": _handle_checkpoint_rollback,
    "harness.projects_list": _handle_projects_list,
    "harness.project_add": _handle_project_add,
    "harness.project_remove": _handle_project_remove,
    "harness.adapters_list": _handle_adapters_list,
}


async def dispatch_harness_request(daemon: Any, conn: Any, req: Any) -> bool:
    """Dispatch a ``harness.*`` request frame. Returns ``True`` if handled."""
    handler = _HANDLERS.get(req.method)
    if handler is None:
        return False
    await handler(daemon, conn, req)
    return True
