"""Centralized Windows-safe hidden subprocess helpers (zero console flashes)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
STARTF_USESHOWWINDOW: int = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
SW_HIDE: int = 0

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

_SCRUBBED_ENV_EXACT: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GEMINI_LIVE_API_KEY",
    }
)
_SCRUBBED_CLEA_ENV_SUFFIXES: tuple[str, ...] = ("_TOKEN", "_API_KEY", "_SECRET")


def build_scrubbed_shell_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a child process environment with sensitive daemon secrets removed."""
    source = dict(os.environ) if base_env is None else dict(base_env)
    scrubbed: dict[str, str] = {}
    for key, val in source.items():
        upper = key.upper()
        if upper in _SCRUBBED_ENV_EXACT:
            continue
        if upper.startswith("CLEA_") and upper.endswith(_SCRUBBED_CLEA_ENV_SUFFIXES):
            continue
        scrubbed[key] = val
    return scrubbed


if sys.platform == "win32":

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class WindowsJobObject:
    """Win32 Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` for tree cleanup.

    Closing the handle immediately terminates all assigned processes and their
    entire descendant process tree, preventing orphaned grandchildren and leaked pipes.
    No-op on non-Windows platforms.
    """

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            k32.SetInformationJobObject.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(handle)
                return
            self._handle = int(handle)
        except Exception as exc:
            logger.debug("WindowsJobObject initialization skipped: %s", exc)
            self._handle = None

    @property
    def active(self) -> bool:
        return self._handle is not None

    def attach_pid(self, pid: int) -> bool:
        """Assign *pid* (and all future child processes) to this Job Object."""
        if self._handle is None or sys.platform != "win32" or pid <= 0:
            return False
        proc_handle = None
        try:
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            proc_handle = k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, int(pid))
            if not proc_handle:
                return False
            return bool(k32.AssignProcessToJobObject(self._handle, proc_handle))
        except Exception as exc:
            logger.debug("WindowsJobObject.attach_pid(%s) failed: %s", pid, exc)
            return False
        finally:
            if proc_handle:
                with contextlib.suppress(Exception):
                    ctypes.windll.kernel32.CloseHandle(proc_handle)

    def close(self) -> None:
        """Close the Job Object handle, killing all remaining processes in the tree."""
        handle = self._handle
        self._handle = None
        if handle is None or sys.platform != "win32":
            return
        with contextlib.suppress(Exception):
            k32 = ctypes.windll.kernel32
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            k32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def kill_process_tree_sync(
    pid: int | None,
    *,
    job: WindowsJobObject | None = None,
) -> None:
    """Synchronously terminate a Windows process tree via Job Object + ``taskkill /T /F``."""
    if job is not None:
        job.close()
    if sys.platform != "win32" or not isinstance(pid, int) or pid <= 0:
        return
    try:
        killer_kwargs = hidden_subprocess_kwargs()
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
            **killer_kwargs,
        )
    except Exception as exc:
        logger.debug("taskkill /PID %s /T /F failed: %s", pid, exc)


_ORIG_WHICH = shutil.which
_ORIG_SUBPROCESS_RUN = subprocess.run
_PS_EXE_CACHE: dict[bool, str] = {}


def hidden_subprocess_kwargs(*, extra_flags: int = 0) -> dict[str, Any]:
    """Return Windows kwargs that suppress console windows for background subprocesses.

    Applies both ``CREATE_NO_WINDOW`` (``0x08000000``) and a hidden ``STARTUPINFO``
    (``STARTF_USESHOWWINDOW`` + ``SW_HIDE``) on Windows. Returns ``{}`` on non-Windows.
    """
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": CREATE_NO_WINDOW | int(extra_flags),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE
        kwargs["startupinfo"] = si
    return kwargs


def resolve_powershell_exe(*, prefer_pwsh: bool = False) -> str | None:
    """Resolve ``powershell.exe`` (or ``pwsh``) via ``shutil.which`` with safe caching."""
    use_cache = shutil.which is _ORIG_WHICH
    if use_cache:
        cached = _PS_EXE_CACHE.get(prefer_pwsh)
        if cached and Path(cached).is_file():
            return cached

    candidates = (
        ("pwsh.exe", "pwsh", "powershell.exe", "powershell")
        if prefer_pwsh
        else ("powershell.exe", "powershell", "pwsh.exe", "pwsh")
    )
    for name in candidates:
        found = shutil.which(name)
        if found:
            if use_cache:
                _PS_EXE_CACHE[prefer_pwsh] = found
            return found
    return None


def _should_apply_hidden_kwargs(
    callable_obj: Any,
    default_fn: Any,
    *,
    force: bool = False,
) -> bool:
    """Return True when hidden Windows kwargs should be merged into a subprocess call."""
    if sys.platform != "win32":
        return False
    if force:
        return True
    return callable_obj is None or callable_obj is default_fn


def _merge_hidden_kwargs(kwargs: dict[str, Any], *, extra_flags: int = 0) -> dict[str, Any]:
    """Merge Windows hidden subprocess kwargs into *kwargs* without mutating the caller's dict."""
    merged = dict(kwargs)
    hidden = hidden_subprocess_kwargs(extra_flags=extra_flags)
    if "creationflags" in hidden:
        existing_flags = int(merged.get("creationflags", 0) or 0)
        merged["creationflags"] = existing_flags | int(hidden["creationflags"])
    if "startupinfo" in hidden and "startupinfo" not in merged:
        merged["startupinfo"] = hidden["startupinfo"]
    return merged


def run_hidden(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    capture_output: bool = True,
    text: bool = True,
    encoding: str | None = "utf-8",
    errors: str | None = "replace",
    check: bool = False,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    stdin: Any = subprocess.DEVNULL,
    extra_flags: int = 0,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Execute a background command with ``shell=False``, hidden flags, and tree cleanup."""
    if kwargs.get("shell"):
        raise ValueError("run_hidden strictly enforces shell=False.")

    if runner is not None or subprocess.run is not _ORIG_SUBPROCESS_RUN:
        effective_runner = runner if runner is not None else subprocess.run
        call_kwargs: dict[str, Any] = dict(kwargs)
        call_kwargs["shell"] = False
        call_kwargs["capture_output"] = capture_output
        call_kwargs["text"] = text
        call_kwargs["check"] = check
        if stdin is not None and "input" not in call_kwargs:
            call_kwargs["stdin"] = stdin
        if text:
            if encoding is not None:
                call_kwargs["encoding"] = encoding
            if errors is not None:
                call_kwargs["errors"] = errors
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        if cwd is not None:
            call_kwargs["cwd"] = str(cwd)
        if env is not None:
            call_kwargs["env"] = dict(env)
        if _should_apply_hidden_kwargs(runner, subprocess.run):
            call_kwargs = _merge_hidden_kwargs(call_kwargs, extra_flags=extra_flags)
        return effective_runner(list(args), **call_kwargs)

    # Real subprocess path: use Popen + WindowsJobObject + taskkill /T /F on timeout
    # so interactive/stuck grandchild processes can NEVER leak or hang pipe reads.
    popen_kwargs: dict[str, Any] = dict(kwargs)
    input_data = popen_kwargs.pop("input", None)
    popen_kwargs["shell"] = False
    if capture_output:
        popen_kwargs.setdefault("stdout", subprocess.PIPE)
        popen_kwargs.setdefault("stderr", subprocess.PIPE)
    if input_data is not None:
        popen_kwargs["stdin"] = subprocess.PIPE
    elif stdin is not None:
        popen_kwargs.setdefault("stdin", stdin)
    popen_kwargs["text"] = text
    if text:
        if encoding is not None:
            popen_kwargs["encoding"] = encoding
        if errors is not None:
            popen_kwargs["errors"] = errors
    if cwd is not None:
        popen_kwargs["cwd"] = str(cwd)
    if env is not None:
        popen_kwargs["env"] = dict(env)

    effective_extra_flags = int(extra_flags)
    if sys.platform == "win32":
        effective_extra_flags |= CREATE_NEW_PROCESS_GROUP
        popen_kwargs = _merge_hidden_kwargs(popen_kwargs, extra_flags=effective_extra_flags)

    cmd_list = list(args)
    job = WindowsJobObject()
    proc: subprocess.Popen[Any] | None = None
    try:
        proc = subprocess.Popen(cmd_list, **popen_kwargs)
        if sys.platform == "win32" and proc.pid:
            job.attach_pid(proc.pid)
        try:
            stdout_val, stderr_val = proc.communicate(input=input_data, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            # Kill entire Windows process tree BEFORE closing pipes / proc.kill so
            # grandchildren cannot keep stdout/stderr pipes open and hang cleanup.
            kill_process_tree_sync(proc.pid, job=job)
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
            partial_out = exc.stdout
            partial_err = exc.stderr
            try:
                rem_out, rem_err = proc.communicate(timeout=2.0)
                if rem_out and not partial_out:
                    partial_out = rem_out
                if rem_err and not partial_err:
                    partial_err = rem_err
            except Exception:
                for pipe in (proc.stdout, proc.stderr, proc.stdin):
                    if pipe is not None:
                        with contextlib.suppress(OSError):
                            pipe.close()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=1.0)
            raise subprocess.TimeoutExpired(
                cmd=cmd_list,
                timeout=timeout if timeout is not None else 0.0,
                output=partial_out,
                stderr=partial_err,
            ) from exc
    finally:
        job.close()

    completed: subprocess.CompletedProcess[Any] = subprocess.CompletedProcess(
        args=cmd_list,
        returncode=int(proc.returncode or 0),
        stdout=stdout_val,
        stderr=stderr_val,
    )
    if check and completed.returncode != 0:
        raise subprocess.CalledProcessError(
            completed.returncode,
            cmd_list,
            output=completed.stdout,
            stderr=completed.stderr,
        )
    return completed


def popen_hidden(
    args: Sequence[str],
    *,
    stdout: Any = subprocess.DEVNULL,
    stderr: Any = subprocess.DEVNULL,
    stdin: Any = subprocess.DEVNULL,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    popen_fn: Callable[..., Any] | None = None,
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """Spawn a background subprocess with ``shell=False`` and hidden Windows console flags."""
    if kwargs.get("shell"):
        raise ValueError("popen_hidden strictly enforces shell=False.")

    effective_popen = popen_fn if popen_fn is not None else subprocess.Popen
    call_kwargs: dict[str, Any] = dict(kwargs)
    call_kwargs["shell"] = False
    call_kwargs["stdout"] = stdout
    call_kwargs["stderr"] = stderr
    call_kwargs["stdin"] = stdin
    if cwd is not None:
        call_kwargs["cwd"] = str(cwd)
    if env is not None:
        call_kwargs["env"] = dict(env)

    if _should_apply_hidden_kwargs(popen_fn, subprocess.Popen):
        call_kwargs = _merge_hidden_kwargs(call_kwargs)

    return effective_popen(list(args), **call_kwargs)


async def create_subprocess_hidden(
    program: str,
    *args: str,
    stdout: Any = asyncio.subprocess.PIPE,
    stderr: Any = asyncio.subprocess.PIPE,
    stdin: Any = asyncio.subprocess.DEVNULL,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    extra_flags: int = 0,
    **kwargs: Any,
) -> asyncio.subprocess.Process:
    """Async wrapper around ``asyncio.create_subprocess_exec`` with hidden Windows flags."""
    call_kwargs: dict[str, Any] = dict(kwargs)
    call_kwargs["stdout"] = stdout
    call_kwargs["stderr"] = stderr
    call_kwargs["stdin"] = stdin
    if cwd is not None:
        call_kwargs["cwd"] = str(cwd)
    if env is not None:
        call_kwargs["env"] = dict(env)
    if sys.platform == "win32":
        call_kwargs = _merge_hidden_kwargs(
            call_kwargs,
            extra_flags=int(extra_flags) | CREATE_NEW_PROCESS_GROUP,
        )

    return await asyncio.create_subprocess_exec(program, *args, **call_kwargs)


async def run_hidden_async(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    encoding: str = "utf-8",
    errors: str = "replace",
) -> subprocess.CompletedProcess[str]:
    """Run a background command asynchronously without blocking the event loop or flashing."""
    cmd = list(args)
    if not cmd:
        raise ValueError("args must contain at least the executable name.")

    job = WindowsJobObject()
    proc = await create_subprocess_hidden(
        cmd[0],
        *cmd[1:],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        cwd=cwd,
        env=env,
    )
    try:
        if sys.platform == "win32" and getattr(proc, "pid", None):
            job.attach_pid(int(proc.pid))
        try:
            if timeout is not None:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            else:
                raw_out, raw_err = await proc.communicate()
        except TimeoutError as exc:
            await asyncio.to_thread(kill_process_tree_sync, getattr(proc, "pid", None), job=job)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 0.0) from exc
    finally:
        job.close()

    stdout_text = (raw_out or b"").decode(encoding, errors=errors)
    stderr_text = (raw_err or b"").decode(encoding, errors=errors)
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=int(proc.returncode or 0),
        stdout=stdout_text,
        stderr=stderr_text,
    )


def run_powershell_hidden(
    command: str,
    *,
    encoded: bool = False,
    timeout: float = 8.0,
    ps_exe: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a background PowerShell command silently with ``CREATE_NO_WINDOW`` and hidden startup."""
    exe = ps_exe or resolve_powershell_exe() or "powershell.exe"
    cmd: list[str] = [
        exe,
        "-NoProfile",
        "-NonInteractive",
    ]
    if encoded:
        encoded_payload = base64.b64encode(command.encode("utf-16le")).decode("ascii")
        cmd.extend(["-EncodedCommand", encoded_payload])
    else:
        cmd.extend(["-Command", command])

    return run_hidden(
        cmd,
        timeout=timeout,
        runner=runner,
        **kwargs,
    )


__all__ = [
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_NO_WINDOW",
    "STARTF_USESHOWWINDOW",
    "SW_HIDE",
    "WindowsJobObject",
    "build_scrubbed_shell_env",
    "create_subprocess_hidden",
    "hidden_subprocess_kwargs",
    "kill_process_tree_sync",
    "popen_hidden",
    "resolve_powershell_exe",
    "run_hidden",
    "run_hidden_async",
    "run_powershell_hidden",
]
