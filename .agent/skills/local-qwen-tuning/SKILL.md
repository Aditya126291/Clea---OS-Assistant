---
name: local-qwen-tuning
description: >-
  Diagnose, configure, and tune Clea's local Ollama qwen3.5:4b OpenAI-compatible
  TaskPlanner and consolidation backend within RTX 3050 6 GB VRAM and 16384-token
  context limits. Use when troubleshooting local planner latency, tool-call JSON
  failures, context truncation, or VRAM/GPU offload regressions.
---

# Local `qwen3.5:4b` Tuning Playbook

## Architecture & Source Files

- **Config routing (`src/clea/config.py`)**:
  - `load_planner_config()` / `build_planner_provider()` route `TaskPlanner` to `OpenAICompatProvider` when `CLEA_PLANNER_PROVIDER=openai_compat` (or `ollama`) or when `CLEA_PLANNER_BASE_URL` is set.
  - `load_consolidation_config()` / `resolve_consolidation_provider()` route background memory consolidation via `CLEA_CONSOLIDATION_USE_PLANNER=1` or explicit `CLEA_CONSOLIDATION_PROVIDER` / `CLEA_CONSOLIDATION_BASE_URL` / `CLEA_CONSOLIDATION_MODEL`.
- **OpenAI-compatible client (`src/clea/providers/openai_compat.py`)**:
  - Defaults: `DEFAULT_OPENAI_COMPAT_BASE_URL = "http://127.0.0.1:11434/v1"`, `DEFAULT_OPENAI_COMPAT_MODEL = "qwen3.5:4b"`, `DEFAULT_OPENAI_COMPAT_TIMEOUT_S = 45.0`.
  - On localhost URLs (`is_localhost_url()`), automatically sets `compact_tool_schemas=True`, defaults `api_key="ollama"` if unset, and `load_planner_config()` auto-defaults `temperature=0.1` when `CLEA_PLANNER_REASONING_EFFORT` is empty or `none`.
  - Sends top-level `reasoning_effort` (NEVER Ollama-native `"think": false`, which `/v1/chat/completions` ignores).
  - Strips inline `<think>...</think>` blocks (`_strip_inline_think_blocks()`) and recovers malformed/fenced/double-encoded tool JSON (`_parse_tool_call_arguments()`).
- **Planner tool-budget gating (`src/clea/core/task_planner.py`)**:
  - Restricts exposed registry tools to `_PLANNER_REGISTRY_ALLOWLIST` (never exposing raw screenshot dumps).
  - For small-context local models, attaches optional tool groups (`_CLIPBOARD_TOOL_GROUP`, `_FILE_TOOL_GROUP`, `_TIMER_TOOL_GROUP`) only when goal keywords match (`_PLANNER_OPTIONAL_TOOL_GROUPS`).

## Hardware & VRAM Target (RTX 3050 — 6 GB VRAM)

- **Model**: `qwen3.5:4b`
- **Context length**: `16384` (`OLLAMA_CONTEXT_LENGTH=16384` in Ollama server environment/settings)
- **GPU placement**: `100% GPU` (0% CPU spillover)
- **Planner env profile** (reference `.env.example`; NEVER edit or print `.env` from agent tools):
  - `CLEA_PLANNER_PROVIDER=openai_compat`
  - `CLEA_PLANNER_BASE_URL=http://127.0.0.1:11434/v1`
  - `CLEA_PLANNER_MODEL=qwen3.5:4b`
  - `CLEA_PLANNER_REASONING_EFFORT=none`
  - `CLEA_PLANNER_TIMEOUT_S=45.0`
  - Optional: `CLEA_CONSOLIDATION_USE_PLANNER=1`

## Step 1: Verify Ollama Reachability, Model Availability & GPU Offload

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 5 |
  Select-Object -ExpandProperty models |
  Select-Object name, size | Format-Table -AutoSize

ollama ps
```

Check `ollama ps` immediately after a local planner call:
- Confirm `PROCESSOR` shows `100% GPU`.
- Confirm `CONTEXT` is `16384` (not default `4096` and not oversized `32768+` that spills to CPU).

## Step 2: Diagnose Common Local Planner Failure Modes

1. **HTTP 400 `"context length"` or `finish_reason='length'` warning in `daemon.log`**:
   - Cause: Ollama is still running at default `4096` context or a large tool/snapshot payload exceeded budget.
   - Fix: Confirm `OLLAMA_CONTEXT_LENGTH=16384` in Ollama settings/service and verify `compact_tool_schemas=True` plus `_PLANNER_OPTIONAL_TOOL_GROUPS` gating in `src/clea/core/task_planner.py`.
2. **Slow responses or hidden reasoning tokens burning latency**:
   - Cause: `CLEA_PLANNER_REASONING_EFFORT` unset or not `"none"`, causing `qwen3.5:4b` to emit long thinking traces.
   - Fix: Verify `CLEA_PLANNER_REASONING_EFFORT=none` and verify `OpenAICompatProvider._build_payload()` emits `"reasoning_effort": "none"`.
3. **Malformed tool arguments or ungrounded coordinates**:
   - Cause: High sampling temperature (`1.0`) or verbose JSON Schema descriptions.
   - Fix: Keep `temperature=0.1` on localhost non-thinking runs and ensure `_parse_tool_call_arguments()` handles trailing commas, markdown fences, and double-encoded JSON strings.
4. **CPU spillover (`< 100% GPU` in `ollama ps`)**:
   - Cause: Model larger than `qwen3.5:4b`, context > `16384`, or multiple models loaded concurrently in Ollama.
   - Fix: Unload extra models and keep only `qwen3.5:4b` at `16384` ctx within the 6 GB VRAM ceiling.

## Step 3: Run Deterministic Mocked Verification

```powershell
uv run --no-sync pytest tests/test_openai_compat_planner.py tests/test_task_planner_split.py -q
uv run --no-sync ruff check src/clea/config.py src/clea/providers/openai_compat.py src/clea/core/task_planner.py
```
