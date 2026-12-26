"""Append-only trajectory store, output hub, event coalescers, CLI runner, engine, and RPCs."""

from clea.harness.checkpoints import CheckpointService
from clea.harness.cli_runner import (
    ADAPTER_DESCRIPTORS,
    EXTERNAL_CLI_ADAPTERS,
    CliAdapterDescriptor,
    CliRunCallbacks,
    CliRunResult,
    CliStreamParser,
    CliToolEvent,
    CliUsage,
    build_adapter_command,
    discover_cli_adapters,
    format_prompt_with_attachments,
    is_external_cli_adapter,
    resolve_cli_executable,
    resolve_spawn_command,
    run_cli_adapter,
    terminate_process_tree,
)
from clea.harness.coalescer import DeltaCoalescer, LiveEventQueueCoalescer
from clea.harness.engine import HarnessEngine
from clea.harness.output_hub import (
    MAX_BUFFER_BYTES,
    MAX_BUFFER_LINES,
    PERSISTED_TAIL_BYTES,
    CommandOutputHub,
)
from clea.harness.rpc import (
    HARNESS_METHODS,
    HARNESS_READONLY_METHODS,
    dispatch_harness_request,
)
from clea.harness.store import HarnessEventStore
from clea.harness.worktrees import WorktreeInfo, WorktreeManager

__all__ = [
    "ADAPTER_DESCRIPTORS",
    "CheckpointService",
    "CliAdapterDescriptor",
    "CliRunCallbacks",
    "CliRunResult",
    "CliStreamParser",
    "CliToolEvent",
    "CliUsage",
    "CommandOutputHub",
    "DeltaCoalescer",
    "EXTERNAL_CLI_ADAPTERS",
    "HARNESS_METHODS",
    "HARNESS_READONLY_METHODS",
    "HarnessEngine",
    "HarnessEventStore",
    "LiveEventQueueCoalescer",
    "MAX_BUFFER_BYTES",
    "MAX_BUFFER_LINES",
    "PERSISTED_TAIL_BYTES",
    "WorktreeInfo",
    "WorktreeManager",
    "build_adapter_command",
    "discover_cli_adapters",
    "dispatch_harness_request",
    "format_prompt_with_attachments",
    "is_external_cli_adapter",
    "resolve_cli_executable",
    "resolve_spawn_command",
    "run_cli_adapter",
    "terminate_process_tree",
]
