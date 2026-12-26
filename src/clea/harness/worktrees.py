"""Optional isolated Windows git worktree manager for Harness runs.

Follows Clea's NTFS junction discipline (``clea-worktree-workflow``):
- Creates worktrees outside the main repo checkout on a dedicated branch.
- Junctions ``.venv`` (only when ``pyproject.toml`` / ``uv.lock`` match base) and
  ``ui\\node_modules`` without running ``pnpm install`` or mutating ``master``.
- Provides ``build_worktree_env()`` / ``detect_pth_leak()`` so direct Python
  scripts inside a junctioned worktree never silently import ``master``'s ``src``
  through an editable ``.pth`` file.
- Safely unlinks **only** NTFS junctions during teardown (never deletes real
  target directories inside the main repo).
"""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from clea.tools.git_workspace import _parse_worktree_porcelain
from clea.tools.subprocess_utils import run_hidden

logger = logging.getLogger(__name__)

DEFAULT_GIT_TIMEOUT_S = 15.0
_PROTECTED_BRANCHES: frozenset[str] = frozenset({"master", "main"})
_SAFE_BRANCH_RE = re.compile(r"^[a-zA-Z0-9._/\-]{1,128}$")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def validate_branch_name(branch_name: str) -> str:
    """Validate that *branch_name* is safe and not a protected trunk branch."""
    cleaned = str(branch_name or "").strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.endswith("/")
        or cleaned.endswith(".lock")
        or ".." in cleaned
        or "//" in cleaned
        or not _SAFE_BRANCH_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid worktree branch name: {branch_name!r}")
    if cleaned in _PROTECTED_BRANCHES:
        raise ValueError(f"Refusing to use protected branch name: {cleaned!r}")
    return cleaned


def is_junction(path: Path) -> bool:
    """Return ``True`` if *path* is an NTFS junction (never follows the link)."""
    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return not stat.S_ISLNK(st.st_mode)
    return False


def build_worktree_env(
    worktree_path: str | Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of *base_env* with ``<worktree>/src`` prepended to ``PYTHONPATH``.

    Prevents junctioned ``.venv`` editable ``.pth`` files from importing the main
    repository's ``src`` package when running direct Python scripts.
    """
    env = dict(os.environ if base_env is None else base_env)
    wt_src = str(Path(worktree_path).expanduser().resolve() / "src")
    existing = env.get("PYTHONPATH", "").strip()
    if existing:
        parts = [p for p in existing.split(os.pathsep) if p]
        if wt_src not in parts:
            env["PYTHONPATH"] = os.pathsep.join([wt_src, *parts])
    else:
        env["PYTHONPATH"] = wt_src
    return env


def detect_pth_leak(worktree_path: str | Path, main_repo_root: str | Path) -> list[Path]:
    """Return any ``.pth`` files in ``<wt>/.venv`` referencing *main_repo_root*."""
    wt = Path(worktree_path).expanduser().resolve()
    main_norm = str(Path(main_repo_root).expanduser().resolve()).lower().replace("/", "\\")
    leaks: list[Path] = []
    site_candidates = [
        wt / ".venv" / "Lib" / "site-packages",
        *wt.glob(".venv/lib/python*/site-packages"),
    ]
    for sp in site_candidates:
        if not sp.is_dir():
            continue
        for pth in sp.glob("*.pth"):
            try:
                content = (
                    pth.read_text(encoding="utf-8", errors="ignore").lower().replace("/", "\\")
                )
            except OSError:
                continue
            if main_norm in content:
                leaks.append(pth)
    return leaks


@dataclass(frozen=True)
class WorktreeInfo:
    repo_root: Path
    worktree_path: Path
    branch_name: str
    base_ref: str
    junctions: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    pth_leaks_detected: bool = False
    created_at: str = field(default_factory=_utc_now_iso)


class WorktreeManager:
    """Creates, inspects, and safely cleans up isolated Windows git worktrees."""

    def __init__(
        self,
        *,
        timeout_s: float = DEFAULT_GIT_TIMEOUT_S,
        run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        junction_fn: Callable[[Path, Path], None] | None = None,
        unlink_junction_fn: Callable[[Path], None] | None = None,
        is_junction_fn: Callable[[Path], bool] | None = None,
    ) -> None:
        self.timeout_s = max(1.0, float(timeout_s))
        self._run_fn = run_fn
        self._junction_fn = junction_fn
        self._unlink_junction_fn = unlink_junction_fn
        self._is_junction_fn = is_junction_fn or is_junction

    def _run(
        self,
        args: list[str],
        *,
        cwd: Path,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = run_hidden(
            args,
            cwd=str(cwd),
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
                f"{' '.join(args)} failed (exit {proc.returncode}): {detail or 'unknown error'}"
            )
        return proc

    def _create_ntfs_junction(self, link_path: Path, target_path: Path) -> None:
        if self._junction_fn is not None:
            self._junction_fn(link_path, target_path)
            return
        if sys.platform != "win32":
            raise RuntimeError("NTFS junctions are only supported on Windows.")
        link_path.parent.mkdir(parents=True, exist_ok=True)
        self._run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            cwd=link_path.parent,
        )

    def _remove_ntfs_junction(self, link_path: Path) -> None:
        if self._unlink_junction_fn is not None:
            self._unlink_junction_fn(link_path)
            return
        if sys.platform != "win32":
            raise RuntimeError("NTFS junction unlinking is only supported on Windows.")
        self._run(["cmd", "/c", "rmdir", str(link_path)], cwd=link_path.parent)

    def _deps_match_base(self, repo_root: Path, base_ref: str) -> bool:
        """Return True when pyproject.toml / uv.lock match between base_ref and working tree."""
        proc = self._run(
            ["git", "diff", "--quiet", base_ref, "--", "pyproject.toml", "uv.lock"],
            cwd=repo_root,
            check=False,
        )
        return proc.returncode == 0

    def list_worktrees(self, repo_root: str | Path) -> list[dict[str, str]]:
        root = Path(repo_root).expanduser().resolve()
        proc = self._run(["git", "worktree", "list", "--porcelain"], cwd=root)
        return _parse_worktree_porcelain(proc.stdout or "")

    def create_worktree(
        self,
        repo_root: str | Path,
        *,
        branch_name: str,
        worktree_path: str | Path | None = None,
        base_ref: str = "master",
        junction_venv: bool = True,
        junction_node_modules: bool = True,
        check_pyproject_changed: bool = True,
    ) -> WorktreeInfo:
        """Create an isolated git worktree with optional NTFS junctions for dependencies."""
        root = Path(repo_root).expanduser().resolve()
        if not root.is_dir() or not (root / ".git").exists():
            raise ValueError(f"Not a git repository root: {root}")
        safe_branch = validate_branch_name(branch_name)
        safe_base = str(base_ref or "").strip()
        if not safe_base or safe_base.startswith("-") or ".." in safe_base:
            raise ValueError(f"Invalid base_ref: {base_ref!r}")

        slug = safe_branch.replace("/", "-")
        target = (
            Path(worktree_path).expanduser().resolve()
            if worktree_path is not None
            else (root.parent / f"{root.name}-wt-{slug}").resolve()
        )
        if target == root or target.is_relative_to(root):
            raise ValueError(
                f"Worktree path must be outside the main repository checkout: {target}"
            )
        if target.exists():
            raise FileExistsError(f"Worktree path already exists: {target}")

        self._run(
            ["git", "-C", str(root), "worktree", "add", "-b", safe_branch, str(target), safe_base],
            cwd=root,
        )

        junctions: list[Path] = []
        warnings: list[str] = []
        pth_leaks_detected = False

        try:
            if junction_venv:
                main_venv = root / ".venv"
                if main_venv.is_dir():
                    if check_pyproject_changed and not self._deps_match_base(root, safe_base):
                        warnings.append(
                            "Skipped .venv junction because pyproject.toml/uv.lock differ "
                            "from base; provision an isolated .venv inside the worktree."
                        )
                    else:
                        wt_venv = target / ".venv"
                        self._create_ntfs_junction(wt_venv, main_venv)
                        junctions.append(wt_venv)
                        leaks = detect_pth_leak(target, root)
                        if leaks:
                            pth_leaks_detected = True
                            warnings.append(
                                "Editable .pth leak detected in junctioned .venv; use "
                                "build_worktree_env() (PYTHONPATH=src) for direct Python scripts."
                            )

            if junction_node_modules:
                main_nm = root / "ui" / "node_modules"
                if main_nm.is_dir():
                    wt_nm = target / "ui" / "node_modules"
                    if (target / "ui").is_dir():
                        self._create_ntfs_junction(wt_nm, main_nm)
                        junctions.append(wt_nm)
        except Exception:
            # Roll back any created junctions, the partial worktree, and the new branch.
            for link in reversed(junctions):
                try:
                    if self._is_junction_fn(link):
                        self._remove_ntfs_junction(link)
                except Exception as cleanup_exc:
                    logger.debug(
                        "Failed to unlink junction %s during rollback: %s",
                        link,
                        cleanup_exc,
                    )
            try:
                self._run(
                    ["git", "-C", str(root), "worktree", "remove", "--force", str(target)],
                    cwd=root,
                    check=False,
                )
                self._run(["git", "-C", str(root), "worktree", "prune"], cwd=root, check=False)
                self._run(
                    ["git", "-C", str(root), "branch", "-D", safe_branch],
                    cwd=root,
                    check=False,
                )
            except Exception as cleanup_exc:
                logger.debug("Failed to roll back worktree %s: %s", target, cleanup_exc)
            raise

        return WorktreeInfo(
            repo_root=root,
            worktree_path=target,
            branch_name=safe_branch,
            base_ref=safe_base,
            junctions=tuple(junctions),
            warnings=tuple(warnings),
            pth_leaks_detected=pth_leaks_detected,
        )

    def remove_worktree(
        self,
        worktree_path: str | Path,
        *,
        repo_root: str | Path,
        delete_branch: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Safely unlink junctions, remove the worktree, prune, and optionally delete branch."""
        root = Path(repo_root).expanduser().resolve()
        target = Path(worktree_path).expanduser().resolve()
        if target == root or target.is_relative_to(root):
            raise ValueError(f"Refusing to remove main repository or nested path: {target}")

        unlinked_junctions: list[str] = []
        skipped_real_dirs: list[str] = []
        for rel in (".venv", os.path.join("ui", "node_modules")):
            cand = target / rel
            if not cand.exists() and not self._is_junction_fn(cand):
                continue
            if self._is_junction_fn(cand):
                self._remove_ntfs_junction(cand)
                unlinked_junctions.append(str(cand))
            else:
                skipped_real_dirs.append(str(cand))

        # Remove gitignored .env inside the worktree only (never touch main repo .env).
        wt_env = target / ".env"
        main_env = (root / ".env").resolve()
        if wt_env.is_file() and wt_env.resolve() != main_env:
            if wt_env.resolve().is_relative_to(target):
                wt_env.unlink()

        remove_args = ["git", "-C", str(root), "worktree", "remove"]
        if force:
            remove_args.append("--force")
        remove_args.append(str(target))
        self._run(remove_args, cwd=root)
        self._run(["git", "-C", str(root), "worktree", "prune"], cwd=root)

        branch_deleted = False
        if delete_branch is not None:
            safe_branch = validate_branch_name(delete_branch)
            self._run(["git", "-C", str(root), "branch", "-d", safe_branch], cwd=root)
            branch_deleted = True

        return {
            "ok": True,
            "worktree_path": str(target),
            "unlinked_junctions": unlinked_junctions,
            "skipped_real_dirs": skipped_real_dirs,
            "branch_deleted": branch_deleted,
        }
