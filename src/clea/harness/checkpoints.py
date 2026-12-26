"""Opt-in git checkpoint capture, bounded unified diffs, and safe rollback.

Strictly opt-in for Harness runs that specify ``workspace_path`` pointing at a
valid Git repository or worktree. Checkpoints are captured into dedicated
lightweight refs (``refs/clea/checkpoints/<run_id>/t<turn>``) using an isolated
temporary ``GIT_INDEX_FILE`` so the user's ``HEAD``, branch, and staging index
are never mutated during capture.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from clea.harness.store import HarnessEventStore
from clea.tools.subprocess_utils import run_hidden

logger = logging.getLogger(__name__)

CHECKPOINT_REF_PREFIX = "refs/clea/checkpoints"
DEFAULT_MAX_DIFF_BYTES = 128 * 1024
DEFAULT_MAX_DIFF_LINES = 4000
DEFAULT_GIT_TIMEOUT_S = 10.0

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")
_SAFE_REF_RE = re.compile(r"^[a-zA-Z0-9._/\-^~]{1,200}$")
_CHECKPOINT_EXCLUDED_PATHSPECS: tuple[str, ...] = (
    ":(exclude,glob)**/.env",
    ":(exclude,glob)**/.env.*",
    ":(exclude,glob)**/*session_token*",
    ":(exclude,glob)**/*extension_bridge.token*",
    ":!.env",
    ":!.env.*",
)
_COMMIT_AUTHOR_ENV: dict[str, str] = {
    "GIT_AUTHOR_NAME": "Clea Harness",
    "GIT_AUTHOR_EMAIL": "harness@localhost",
    "GIT_COMMITTER_NAME": "Clea Harness",
    "GIT_COMMITTER_EMAIL": "harness@localhost",
}


def _validate_run_id_segment(run_id: str) -> str:
    cleaned = str(run_id or "").strip()
    if not _SAFE_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid checkpoint run_id segment: {run_id!r}")
    return cleaned


def _validate_git_ref(ref: str) -> str:
    cleaned = str(ref or "").strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or any(ord(ch) < 32 for ch in cleaned)
        or not _SAFE_REF_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid git ref: {ref!r}")
    return cleaned


def _bound_unified_diff(
    diff_text: str,
    *,
    max_bytes: int,
    max_lines: int,
) -> tuple[str, int, bool]:
    """Truncate unified diff text cleanly at line boundaries within byte & line caps."""
    if not diff_text:
        return ("", 0, False)
    normalized = diff_text.replace("\r\n", "\n")
    lines = normalized.splitlines()
    total_lines = len(lines)
    kept: list[str] = []
    used_bytes = 0
    truncated = False

    for line in lines:
        if len(kept) >= max_lines:
            truncated = True
            break
        line_bytes = len((line + "\n").encode("utf-8", errors="replace"))
        if used_bytes + line_bytes > max_bytes and kept:
            truncated = True
            break
        if used_bytes + line_bytes > max_bytes and not kept:
            encoded = line.encode("utf-8", errors="replace")[:max_bytes]
            kept.append(encoded.decode("utf-8", errors="ignore"))
            truncated = True
            break
        kept.append(line)
        used_bytes += line_bytes

    bounded = "\n".join(kept)
    if bounded and normalized.endswith("\n") and not truncated:
        bounded += "\n"
    return (bounded, total_lines, truncated)


@dataclass(frozen=True)
class CheckpointDiffPayload:
    ok: bool
    run_id: str
    checkpoint_id: str | None = None
    from_ref: str = ""
    to_ref: str = ""
    diff: str = ""
    diff_stat: str = ""
    changed_files: list[str] = None  # type: ignore[assignment]
    total_lines: int = 0
    truncated: bool = False
    error: str | None = None

    def __post_init__(self) -> None:
        if self.changed_files is None:
            object.__setattr__(self, "changed_files", [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "checkpoint_id": self.checkpoint_id,
            "from_ref": self.from_ref,
            "to_ref": self.to_ref,
            "diff": self.diff,
            "diff_stat": self.diff_stat,
            "changed_files": list(self.changed_files),
            "total_lines": self.total_lines,
            "truncated": self.truncated,
            "error": self.error,
        }


@dataclass(frozen=True)
class CheckpointRollbackPayload:
    ok: bool
    run_id: str
    checkpoint_id: str
    from_ref: str = ""
    to_ref: str = ""
    rolled_back: bool = False
    restored_files: list[str] = None  # type: ignore[assignment]
    message: str = ""
    error: str | None = None

    def __post_init__(self) -> None:
        if self.restored_files is None:
            object.__setattr__(self, "restored_files", [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "checkpoint_id": self.checkpoint_id,
            "from_ref": self.from_ref,
            "to_ref": self.to_ref,
            "rolled_back": self.rolled_back,
            "restored_files": list(self.restored_files),
            "message": self.message,
            "error": self.error,
        }


class CheckpointService:
    """Manages opt-in lightweight git checkpoints for workspace-bound Harness runs."""

    def __init__(
        self,
        store: HarnessEventStore,
        *,
        max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
        max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
        timeout_s: float = DEFAULT_GIT_TIMEOUT_S,
        run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.store = store
        self.max_diff_bytes = max(1024, int(max_diff_bytes))
        self.max_diff_lines = max(10, int(max_diff_lines))
        self.timeout_s = max(1.0, float(timeout_s))
        self._run_fn = run_fn

    def _git(
        self,
        repo_dir: Path,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        full_env: dict[str, str] | None = None
        if env is not None:
            full_env = {**os.environ, **env}
        proc = run_hidden(
            ["git", *args],
            cwd=str(repo_dir),
            env=full_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout_s,
            check=False,
            runner=self._run_fn,
        )
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): {detail or 'unknown error'}"
            )
        return proc

    def resolve_repo_root(self, workspace_path: str | Path | None) -> Path | None:
        """Return resolved git repository/worktree root, or ``None`` if opt-in not applicable."""
        if workspace_path is None:
            return None
        raw = str(workspace_path).strip()
        if not raw or any(ord(ch) < 32 for ch in raw):
            return None
        try:
            candidate = Path(raw).expanduser().resolve()
        except OSError:
            return None
        if not candidate.is_dir():
            return None
        proc = self._git(candidate, ["rev-parse", "--show-toplevel"], check=False)
        if proc.returncode != 0:
            return None
        top = (proc.stdout or "").strip()
        if not top:
            return None
        try:
            return Path(top).resolve()
        except OSError:
            return None

    def get_current_branch(self, workspace_path: str | Path | None) -> str | None:
        """Return current branch name (or ``HEAD`` when detached), or ``None`` if non-git."""
        repo = self.resolve_repo_root(workspace_path)
        if repo is None:
            return None
        proc = self._git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        if proc.returncode != 0:
            return None
        branch = (proc.stdout or "").strip()
        return branch or None

    def _resolve_commit_sha(self, repo: Path, ref: str) -> str | None:
        safe_ref = _validate_git_ref(ref)
        proc = self._git(repo, ["rev-parse", "--verify", f"{safe_ref}^{{commit}}"], check=False)
        if proc.returncode != 0:
            return None
        sha = (proc.stdout or "").strip()
        return sha or None

    def _resolve_tree_sha(self, repo: Path, ref: str) -> str | None:
        safe_ref = _validate_git_ref(ref)
        proc = self._git(repo, ["rev-parse", "--verify", f"{safe_ref}^{{tree}}"], check=False)
        if proc.returncode != 0:
            return None
        sha = (proc.stdout or "").strip()
        return sha or None

    def _snapshot_working_tree_commit(
        self,
        repo: Path,
        *,
        parent_sha: str,
        message: str,
    ) -> tuple[str, str]:
        """Snapshot working tree (excluding secret files) into a detached commit + tree SHA.

        Uses an isolated ``GIT_INDEX_FILE`` so the user's ``HEAD`` and staging
        index are never modified.
        """
        with tempfile.TemporaryDirectory(prefix="clea_ckpt_idx_") as td:
            idx_path = Path(td) / "index"
            idx_env = {"GIT_INDEX_FILE": str(idx_path)}
            self._git(repo, ["read-tree", parent_sha], env=idx_env)
            # Stage working-tree changes (including untracked non-ignored files),
            # explicitly excluding secret/token files from checkpoint refs.
            self._git(
                repo,
                ["add", "-A", "--", ".", *_CHECKPOINT_EXCLUDED_PATHSPECS],
                env=idx_env,
            )
            tree_sha = self._git(repo, ["write-tree"], env=idx_env).stdout.strip()
            commit_sha = self._git(
                repo,
                ["commit-tree", tree_sha, "-p", parent_sha, "-m", message],
                env={**idx_env, **_COMMIT_AUTHOR_ENV},
            ).stdout.strip()
        return (commit_sha, tree_sha)

    def _snapshot_working_tree_only(self, repo: Path, *, base_sha: str) -> str:
        """Compute current working-tree SHA via temp index without creating any commit or ref."""
        with tempfile.TemporaryDirectory(prefix="clea_ckpt_chk_") as td:
            idx_path = Path(td) / "index"
            idx_env = {"GIT_INDEX_FILE": str(idx_path)}
            self._git(repo, ["read-tree", base_sha], env=idx_env)
            self._git(
                repo,
                ["add", "-A", "--", ".", *_CHECKPOINT_EXCLUDED_PATHSPECS],
                env=idx_env,
            )
            return self._git(repo, ["write-tree"], env=idx_env).stdout.strip()

    def _ref_name(self, run_id: str, label: str) -> str:
        safe_run = _validate_run_id_segment(run_id)
        safe_label = _validate_run_id_segment(label)
        return f"{CHECKPOINT_REF_PREFIX}/{safe_run}/{safe_label}"

    def capture_baseline(
        self,
        run_id: str,
        workspace_path: str | Path | None,
    ) -> str | None:
        """Capture lightweight baseline ref (``t0``) before mutations begin.

        Returns the ref name, or ``None`` if *workspace_path* is unset, non-git,
        or has no initial ``HEAD`` commit.
        """
        repo = self.resolve_repo_root(workspace_path)
        if repo is None:
            return None
        head_sha = self._resolve_commit_sha(repo, "HEAD")
        if head_sha is None:
            return None
        ref = self._ref_name(run_id, "t0")
        try:
            commit_sha, _ = self._snapshot_working_tree_commit(
                repo,
                parent_sha=head_sha,
                message=f"clea checkpoint baseline ({run_id})",
            )
            self._git(repo, ["update-ref", ref, commit_sha])
            return ref
        except Exception as exc:
            logger.debug("Checkpoint baseline capture skipped for %s: %s", run_id, exc)
            return None

    def capture_turn_checkpoint(
        self,
        run_id: str,
        workspace_path: str | Path | None,
        *,
        turn_index: int,
        from_ref: str | None = None,
        include_empty: bool = False,
    ) -> dict[str, Any] | None:
        """Capture ``from_ref..to_ref`` checkpoint for a mutating workspace turn.

        Returns the persisted checkpoint dict, or ``None`` when no git repo is
        configured or no changes occurred relative to ``from_ref``.
        """
        repo = self.resolve_repo_root(workspace_path)
        if repo is None:
            return None
        head_sha = self._resolve_commit_sha(repo, "HEAD")
        if head_sha is None:
            return None

        resolved_from_ref = from_ref
        if not resolved_from_ref:
            latest = self.store.latest_checkpoint(run_id)
            if latest is not None:
                resolved_from_ref = str(latest["to_ref"])
            else:
                baseline_candidate = self._ref_name(run_id, "t0")
                if self._resolve_commit_sha(repo, baseline_candidate) is not None:
                    resolved_from_ref = baseline_candidate
                else:
                    resolved_from_ref = "HEAD"

        from_sha = self._resolve_commit_sha(repo, resolved_from_ref)
        if from_sha is None:
            from_sha = head_sha
            resolved_from_ref = "HEAD"

        safe_turn = max(1, int(turn_index))
        to_ref = self._ref_name(run_id, f"t{safe_turn}")

        try:
            to_commit_sha, _ = self._snapshot_working_tree_commit(
                repo,
                parent_sha=from_sha,
                message=f"clea checkpoint run={run_id} turn={safe_turn}",
            )
            diff_names_proc = self._git(
                repo,
                ["diff", "--name-only", from_sha, to_commit_sha, "--"],
            )
            changed_files = [
                ln.strip() for ln in (diff_names_proc.stdout or "").splitlines() if ln.strip()
            ]
            if not changed_files and not include_empty:
                return None

            shortstat = self._git(
                repo,
                ["diff", "--shortstat", from_sha, to_commit_sha, "--"],
            ).stdout.strip()
            self._git(repo, ["update-ref", to_ref, to_commit_sha])
            ckpt_id = f"ckpt-{safe_turn}-{uuid4().hex[:8]}"
            return self.store.save_checkpoint(
                checkpoint_id=ckpt_id,
                run_id=run_id,
                turn_index=safe_turn,
                from_ref=resolved_from_ref,
                to_ref=to_ref,
                diff_stat=shortstat,
                changed_files=changed_files,
            )
        except Exception as exc:
            logger.debug(
                "Checkpoint capture skipped for run=%s turn=%s: %s",
                run_id,
                safe_turn,
                exc,
            )
            return None

    def get_diff(
        self,
        run_id: str,
        checkpoint_id: str | None = None,
        *,
        max_bytes: int | None = None,
        max_lines: int | None = None,
    ) -> CheckpointDiffPayload:
        """Return bounded unified diff for a run checkpoint (defaults to latest)."""
        run_row = self.store.get_run(run_id)
        if run_row is None:
            return CheckpointDiffPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                error=f"Harness run '{run_id}' not found.",
            )
        ws = run_row.get("workspace_path")
        repo = self.resolve_repo_root(ws)
        if repo is None:
            return CheckpointDiffPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                error="Run has no valid git workspace_path for checkpoint diff.",
            )

        if checkpoint_id:
            ckpt = self.store.get_checkpoint(checkpoint_id)
            if ckpt is None or str(ckpt["run_id"]) != run_id:
                return CheckpointDiffPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    error=f"Checkpoint '{checkpoint_id}' not found for run '{run_id}'.",
                )
        else:
            ckpt = self.store.latest_checkpoint(run_id)
            if ckpt is None:
                return CheckpointDiffPayload(
                    ok=True,
                    run_id=run_id,
                    checkpoint_id=None,
                    diff="",
                    diff_stat="",
                    changed_files=[],
                    total_lines=0,
                    truncated=False,
                )

        from_ref = str(ckpt["from_ref"])
        to_ref = str(ckpt["to_ref"])
        from_sha = self._resolve_commit_sha(repo, from_ref)
        to_sha = self._resolve_commit_sha(repo, to_ref)
        if from_sha is None or to_sha is None:
            return CheckpointDiffPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=str(ckpt["checkpoint_id"]),
                from_ref=from_ref,
                to_ref=to_ref,
                error="One or both checkpoint git refs could not be resolved.",
            )

        diff_proc = self._git(
            repo,
            ["diff", "--no-color", "--unified=3", from_sha, to_sha, "--"],
            check=False,
        )
        if diff_proc.returncode != 0:
            detail = (diff_proc.stderr or diff_proc.stdout or "").strip()
            return CheckpointDiffPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=str(ckpt["checkpoint_id"]),
                from_ref=from_ref,
                to_ref=to_ref,
                error=detail or "Failed to compute git diff.",
            )

        eff_max_bytes = self.max_diff_bytes if max_bytes is None else max(1024, int(max_bytes))
        eff_max_lines = self.max_diff_lines if max_lines is None else max(10, int(max_lines))
        bounded, total_lines, truncated = _bound_unified_diff(
            diff_proc.stdout or "",
            max_bytes=eff_max_bytes,
            max_lines=eff_max_lines,
        )
        return CheckpointDiffPayload(
            ok=True,
            run_id=run_id,
            checkpoint_id=str(ckpt["checkpoint_id"]),
            from_ref=from_ref,
            to_ref=to_ref,
            diff=bounded,
            diff_stat=str(ckpt.get("diff_stat") or ""),
            changed_files=list(ckpt.get("changed_files") or []),
            total_lines=total_lines,
            truncated=truncated,
        )

    def rollback(
        self,
        run_id: str,
        checkpoint_id: str,
        *,
        confirm: bool = False,
        expected_current_ref: str | None = None,
    ) -> CheckpointRollbackPayload:
        """Roll back workspace files to ``checkpoint.from_ref`` after strict safety checks.

        Refuses to mutate git state unless:
        - ``confirm=True`` (explicit destructive confirmation)
        - ``workspace_path`` resolves to a valid git repo/worktree
        - both ``from_ref`` and ``to_ref`` resolve cleanly
        - ``expected_current_ref`` (when provided) matches current ``HEAD``
        - the current working tree matches ``to_ref`` (rejects dirty/diverged state)
        """
        if confirm is not True:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                rolled_back=False,
                error="Checkpoint rollback is destructive and requires confirm=True.",
            )

        run_row = self.store.get_run(run_id)
        if run_row is None:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                error=f"Harness run '{run_id}' not found.",
            )
        repo = self.resolve_repo_root(run_row.get("workspace_path"))
        if repo is None:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                error="Run has no valid git workspace_path for rollback.",
            )

        ckpt = self.store.get_checkpoint(checkpoint_id)
        if ckpt is None or str(ckpt["run_id"]) != run_id:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                error=f"Checkpoint '{checkpoint_id}' not found for run '{run_id}'.",
            )

        from_ref = str(ckpt["from_ref"])
        to_ref = str(ckpt["to_ref"])
        from_sha = self._resolve_commit_sha(repo, from_ref)
        to_sha = self._resolve_commit_sha(repo, to_ref)
        if from_sha is None or to_sha is None:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                from_ref=from_ref,
                to_ref=to_ref,
                error="Checkpoint refs are missing or invalid.",
            )

        head_sha = self._resolve_commit_sha(repo, "HEAD")
        if head_sha is None:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                from_ref=from_ref,
                to_ref=to_ref,
                error="Current HEAD commit could not be resolved.",
            )

        if expected_current_ref is not None and expected_current_ref.strip():
            expected_sha = self._resolve_commit_sha(repo, expected_current_ref)
            if expected_sha is None or expected_sha != head_sha:
                return CheckpointRollbackPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    from_ref=from_ref,
                    to_ref=to_ref,
                    error=(
                        "HEAD does not match expected_current_ref; "
                        "aborting rollback to avoid losing commits."
                    ),
                )

        from_tree = self._resolve_tree_sha(repo, from_sha)
        to_tree = self._resolve_tree_sha(repo, to_sha)
        if from_tree is None or to_tree is None:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                from_ref=from_ref,
                to_ref=to_ref,
                error="Checkpoint tree objects could not be resolved.",
            )

        current_tree = self._snapshot_working_tree_only(repo, base_sha=head_sha)
        if current_tree == from_tree:
            return CheckpointRollbackPayload(
                ok=True,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                from_ref=from_ref,
                to_ref=to_ref,
                rolled_back=False,
                restored_files=[],
                message="Workspace already matches checkpoint target ref.",
            )
        if current_tree != to_tree:
            return CheckpointRollbackPayload(
                ok=False,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                from_ref=from_ref,
                to_ref=to_ref,
                rolled_back=False,
                error=(
                    "Workspace is dirty or has diverged from checkpoint to_ref; "
                    "commit or stash external edits before rolling back."
                ),
            )

        # Compute exact file delta from_ref..to_ref with --no-renames so we only
        # restore affected paths and remove files added by the checkpoint turn
        # (never run `git reset --hard` or follow user diff.renames config).
        status_proc = self._git(
            repo,
            ["diff", "--no-renames", "--name-status", "-z", from_sha, to_sha, "--"],
        )
        tokens = [tok for tok in (status_proc.stdout or "").split("\0") if tok]
        restore_paths: list[str] = []
        delete_paths: list[str] = []
        idx = 0
        while idx < len(tokens):
            code = tokens[idx]
            idx += 1
            if code.startswith(("R", "C")) and idx + 1 < len(tokens):
                old_path = tokens[idx]
                new_path = tokens[idx + 1]
                idx += 2
                restore_paths.append(old_path)
                delete_paths.append(new_path)
            elif idx < len(tokens):
                path_val = tokens[idx]
                idx += 1
                if code == "A":
                    delete_paths.append(path_val)
                else:
                    restore_paths.append(path_val)

        # Refuse any path that escapes repo root (traversal / parent-symlink defense).
        # For delete_paths, check the parent directory without following a leaf symlink
        # so unlinking removes the symlink itself rather than its target file.
        repo_resolved = repo.resolve()
        for rel in restore_paths:
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                return CheckpointRollbackPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    from_ref=from_ref,
                    to_ref=to_ref,
                    error=f"Refusing rollback path outside repository root: {rel!r}",
                )
            parent_resolved = (repo_resolved / rel_path).parent.resolve()
            target_resolved = (repo_resolved / rel_path).resolve()
            if not parent_resolved.is_relative_to(repo_resolved) or not (
                target_resolved.is_relative_to(repo_resolved)
            ):
                return CheckpointRollbackPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    from_ref=from_ref,
                    to_ref=to_ref,
                    error=f"Refusing rollback path outside repository root: {rel!r}",
                )
        for rel in delete_paths:
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                return CheckpointRollbackPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    from_ref=from_ref,
                    to_ref=to_ref,
                    error=f"Refusing rollback path outside repository root: {rel!r}",
                )
            raw_target = repo_resolved / rel_path
            if not raw_target.parent.resolve().is_relative_to(repo_resolved):
                return CheckpointRollbackPayload(
                    ok=False,
                    run_id=run_id,
                    checkpoint_id=checkpoint_id,
                    from_ref=from_ref,
                    to_ref=to_ref,
                    error=f"Refusing rollback path outside repository root: {rel!r}",
                )

        if restore_paths:
            self._git(repo, ["checkout", from_sha, "--", *restore_paths])
        for rel in delete_paths:
            raw_target = repo_resolved / rel
            if raw_target.parent.resolve().is_relative_to(repo_resolved) and (
                raw_target.is_symlink() or raw_target.is_file()
            ):
                raw_target.unlink()

        # Restore staging index entries for affected paths relative to HEAD (never --hard).
        affected = list(dict.fromkeys([*restore_paths, *delete_paths]))
        if affected:
            self._git(repo, ["reset", "HEAD", "--", *affected], check=False)

        return CheckpointRollbackPayload(
            ok=True,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
            from_ref=from_ref,
            to_ref=to_ref,
            rolled_back=True,
            restored_files=affected,
            message=f"Rolled back {len(affected)} file(s) to {from_ref}.",
        )

    def cleanup_refs(self, run_id: str) -> int:
        """Delete lightweight checkpoint refs under ``refs/clea/checkpoints/<run_id>/``."""
        run_row = self.store.get_run(run_id)
        if run_row is None:
            return 0
        repo = self.resolve_repo_root(run_row.get("workspace_path"))
        if repo is None:
            return 0
        prefix = f"{CHECKPOINT_REF_PREFIX}/{_validate_run_id_segment(run_id)}/"
        proc = self._git(
            repo,
            ["for-each-ref", "--format=%(refname)", prefix],
            check=False,
        )
        if proc.returncode != 0:
            return 0
        refs = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        deleted = 0
        for ref in refs:
            if not ref.startswith(prefix):
                continue
            del_proc = self._git(repo, ["update-ref", "-d", ref], check=False)
            if del_proc.returncode == 0:
                deleted += 1
        return deleted
