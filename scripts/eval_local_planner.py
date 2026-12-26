"""Safe standalone benchmark for Clea's local Ollama TaskPlanner (e.g. qwen3.5:4b).

Exercises Clea's real ``TaskPlanner``, ``OpenAICompatProvider``, compact prompts,
and real tool schemas against a local OpenAI-compatible Ollama endpoint while
using 100% mocked, dry-run tool handlers (ZERO live OS mutations, ZERO writes
to ``%LOCALAPPDATA%\\clea``, ZERO ``.env`` edits, ZERO secret logging).

Usage:
    uv run --no-sync python scripts/eval_local_planner.py
    uv run --no-sync python scripts/eval_local_planner.py --model qwen3.5:4b --num-ctx 16384
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

from clea.core.task_planner import (
    _COMPACT_PLANNER_SYSTEM_PROMPT,
    _PLANNER_SYSTEM_PROMPT,
    TaskPlanner,
)
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage
from clea.providers.openai_compat import (
    DEFAULT_OPENAI_COMPAT_BASE_URL,
    DEFAULT_OPENAI_COMPAT_MODEL,
    OpenAICompatProvider,
    _to_openai_tools,
)
from clea.tools import (
    ClipboardService,
    TimerManager,
    register_builtin_tools,
    register_clipboard_tools,
    register_file_tools,
    register_system_control_tools,
    register_timer_tools,
    register_windows_os_tools,
)
from clea.tools.registry import AuditLogger, ToolDefinition, ToolRegistry


@dataclass
class HopMetric:
    hop: int
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    thought_tokens: int | None
    total_tokens: int | None
    tools_count: int
    tool_calls: list[str] = field(default_factory=list)
    malformed_args: int = 0


@dataclass
class ScenarioResult:
    name: str
    goal: str
    passed: bool
    reason: str
    ok: bool
    goal_verified: bool
    steps_taken: int
    abort_reason: str | None
    total_latency_ms: float
    tools_exposed: int
    tool_sequence: list[str]
    valid_tool_calls: int
    total_tool_calls: int
    hops: list[HopMetric]
    summary: str


@dataclass
class TrajectoryReplayCase:
    run_id: str
    goal: str
    expected_tools: list[str]
    recorded_results_by_tool: dict[str, list[dict[str, Any]]]
    expected_verified: bool | None = None


def parse_trajectory_jsonl(path: Path) -> list[TrajectoryReplayCase]:
    """Parse exported Harness trajectory JSONL files into deterministic dry-run replay cases."""
    raw_text = path.read_text(encoding="utf-8-sig")
    events_by_run: dict[str, list[dict[str, Any]]] = {}
    for line_num, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSONL at {path}:{line_num}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"Expected JSON object at {path}:{line_num}")
        run_id = str(obj.get("run_id") or "replay-run")
        events_by_run.setdefault(run_id, []).append(obj)

    cases: list[TrajectoryReplayCase] = []
    for run_id, evs in events_by_run.items():
        sorted_evs = sorted(evs, key=lambda e: int(e.get("seq") or 0))
        latest_items: dict[str, tuple[int, dict[str, Any]]] = {}
        goal = ""
        expected_verified: bool | None = None

        for ev in sorted_evs:
            ev_type = str(ev.get("event_type") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if ev_type == "run_updated":
                if not goal and isinstance(payload.get("goal"), str) and payload["goal"].strip():
                    goal = payload["goal"].strip()
                if isinstance(payload.get("goal_verified"), bool):
                    expected_verified = payload["goal_verified"]
                continue
            if ev_type != "item_updated":
                continue
            item_id = str(ev.get("item_id") or payload.get("item_id") or "")
            seq = int(ev.get("seq") or payload.get("seq") or 0)
            if not item_id:
                continue
            if item_id in latest_items:
                first_seq = latest_items[item_id][0]
                latest_items[item_id] = (first_seq, payload)
            else:
                latest_items[item_id] = (seq, payload)

        ordered_items = [
            item for _, item in sorted(latest_items.values(), key=lambda pair: pair[0])
        ]
        expected_tools: list[str] = []
        recorded_results: dict[str, list[dict[str, Any]]] = {}

        _non_tool_kinds = {
            "user_goal",
            "plan",
            "reasoning",
            "approval",
            "checkpoint",
            "compaction",
            "steering",
            "summary",
        }
        for item in ordered_items:
            kind = str(item.get("kind") or "")
            if kind == "user_goal" and not goal:
                txt = str(item.get("text") or "").strip()
                if txt:
                    goal = txt
                continue
            if kind == "summary" and isinstance(item.get("goal_verified"), bool):
                expected_verified = item["goal_verified"]
                continue
            if kind in _non_tool_kinds:
                continue
            tool_name = item.get("tool")
            if isinstance(tool_name, str) and tool_name.strip():
                tname = tool_name.strip()
                expected_tools.append(tname)
                res_obj = item.get("result")
                if isinstance(res_obj, dict):
                    recorded_results.setdefault(tname, []).append(dict(res_obj))
                else:
                    recorded_results.setdefault(tname, []).append(
                        {
                            "ok": item.get("status") != "error",
                            "goal_verified": bool(item.get("goal_verified", False)),
                            "verification_scope": str(
                                item.get("verification_scope") or "dispatch_only"
                            ),
                        }
                    )

        if not goal:
            continue
        cases.append(
            TrajectoryReplayCase(
                run_id=run_id,
                goal=goal,
                expected_tools=expected_tools,
                recorded_results_by_tool=recorded_results,
                expected_verified=expected_verified,
            )
        )
    return cases


def _build_replay_registry(
    tmp_dir: Path,
    case: TrajectoryReplayCase,
    calls_log: list[str],
) -> ToolRegistry:
    """Build dry-run registry replaying recorded results for *case* (zero OS mutations)."""
    schema_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_dir / "schema_audit.jsonl"))
    register_builtin_tools(schema_reg)
    register_file_tools(schema_reg)
    register_timer_tools(schema_reg, TimerManager(storage_path=tmp_dir / "timers.json"))
    register_system_control_tools(schema_reg)
    register_clipboard_tools(schema_reg, ClipboardService())
    register_windows_os_tools(schema_reg)

    cursors: dict[str, int] = {}
    replay_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_dir / "replay_audit.jsonl"))

    def _make_handler(tool_name: str):
        def _stub(**kwargs: Any) -> dict[str, Any]:
            del kwargs
            calls_log.append(tool_name)
            recorded = case.recorded_results_by_tool.get(tool_name)
            if recorded:
                idx = cursors.get(tool_name, 0)
                cursors[tool_name] = idx + 1
                chosen = recorded[idx] if idx < len(recorded) else recorded[-1]
                return dict(chosen)
            return {
                "ok": True,
                "status": "replayed_stub",
                "goal_verified": True,
                "verification_scope": "dispatch_only",
            }

        return _stub

    for defn in schema_reg.list_definitions():
        replay_reg.register(
            name=defn.name,
            description=defn.description,
            input_schema=defn.input_schema,
            risk_level=defn.risk_level,
            auto_approve=True,
            handler=_make_handler(defn.name),
            policy=defn.policy,
        )
    return replay_reg


async def _run_replay_trajectory(
    args: argparse.Namespace,
    *,
    provider_override: LLMProvider | None = None,
) -> dict[str, Any]:
    replay_path = Path(args.replay_trajectory)
    if not replay_path.is_file():
        raise FileNotFoundError(f"Trajectory JSONL file not found: {replay_path}")
    cases = parse_trajectory_jsonl(replay_path)
    if not cases:
        raise ValueError(f"No replayable runs with a user_goal found in {replay_path}")

    with tempfile.TemporaryDirectory(prefix="clea_replay_local_") as td:
        tmp_dir = Path(td)
        base_provider: LLMProvider = (
            provider_override
            if provider_override is not None
            else OpenAICompatProvider(
                base_url=args.base_url,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                temperature=args.temperature,
                timeout_s=args.timeout,
            )
        )

        replay_results: list[dict[str, Any]] = []
        all_hops: list[HopMetric] = []
        total_tc = 0
        valid_tc = 0

        for case in cases:
            calls_log: list[str] = []
            reg = _build_replay_registry(tmp_dir, case, calls_log)
            inst_provider = _InstrumentedProvider(base_provider)  # type: ignore[arg-type]
            planner = TaskPlanner(registry=reg, provider=inst_provider, max_steps=8)
            exposed_tools = planner.build_tool_definitions(case.goal)
            exposed_names = {t.name for t in exposed_tools}

            t0 = time.perf_counter()
            run_res = await planner.run_task(case.goal)
            total_ms = (time.perf_counter() - t0) * 1000.0

            case_total_tc = sum(len(h.tool_calls) for h in inst_provider.hops)
            case_valid_tc = sum(
                max(0, sum(1 for name in h.tool_calls if name in exposed_names) - h.malformed_args)
                for h in inst_provider.hops
            )
            exp_set = set(case.expected_tools)
            act_set = set(calls_log)
            tool_recall = (len(exp_set & act_set) / len(exp_set)) if exp_set else 1.0

            total_tc += case_total_tc
            valid_tc += case_valid_tc
            all_hops.extend(inst_provider.hops)

            verified_match = (
                case.expected_verified is None or run_res.goal_verified == case.expected_verified
            )
            passed = (case_valid_tc == case_total_tc) and (tool_recall >= 0.5) and verified_match
            replay_results.append(
                {
                    "run_id": case.run_id,
                    "goal": case.goal,
                    "passed": passed,
                    "expected_tools": case.expected_tools,
                    "actual_tools": calls_log,
                    "tool_recall": round(tool_recall, 4),
                    "expected_verified": case.expected_verified,
                    "goal_verified": run_res.goal_verified,
                    "steps_taken": run_res.steps_taken,
                    "tools_exposed": len(exposed_tools),
                    "valid_tool_calls": case_valid_tc,
                    "total_tool_calls": case_total_tc,
                    "total_latency_ms": round(total_ms, 1),
                    "hops": [
                        {
                            "hop": h.hop,
                            "latency_ms": round(h.latency_ms, 1),
                            "input_tokens": h.input_tokens,
                            "output_tokens": h.output_tokens,
                            "tool_calls": h.tool_calls,
                            "malformed_args": h.malformed_args,
                        }
                        for h in inst_provider.hops
                    ],
                    "summary": run_res.summary,
                }
            )

    ollama_ps_raw, ollama_ps_rows = (
        ("<skipped: provider override>", [])
        if provider_override is not None
        else _check_ollama_ps()
    )
    hop_latencies = [h.latency_ms for h in all_hops]
    prompt_toks = [h.input_tokens for h in all_hops if h.input_tokens is not None]
    comp_toks = [h.output_tokens for h in all_hops if h.output_tokens is not None]
    recalls = [r["tool_recall"] for r in replay_results]

    return {
        "mode": "replay_trajectory",
        "trajectory_path": str(replay_path),
        "config": {
            "base_url": args.base_url,
            "model": args.model,
            "num_ctx_target": args.num_ctx,
            "reasoning_effort": args.reasoning_effort,
            "temperature": args.temperature,
        },
        "aggregate": {
            "runs_passed": sum(1 for r in replay_results if r["passed"]),
            "runs_total": len(replay_results),
            "avg_tool_recall": round(statistics.mean(recalls), 4) if recalls else 1.0,
            "valid_tool_calls": valid_tc,
            "total_tool_calls": total_tc,
            "valid_tool_call_rate": (round(valid_tc / total_tc, 4) if total_tc else 1.0),
            "total_hops": len(all_hops),
            "hop_latency_avg_ms": round(statistics.mean(hop_latencies), 1)
            if hop_latencies
            else 0.0,
            "prompt_tokens_avg": round(statistics.mean(prompt_toks), 1) if prompt_toks else None,
            "prompt_tokens_max": max(prompt_toks) if prompt_toks else None,
            "completion_tokens_avg": round(statistics.mean(comp_toks), 1) if comp_toks else None,
            "ctx_peak_utilization_pct": (
                round((max(prompt_toks) / args.num_ctx) * 100.0, 2)
                if prompt_toks and args.num_ctx > 0
                else None
            ),
        },
        "runs": replay_results,
        "ollama_ps_raw": ollama_ps_raw,
        "ollama_ps_rows": ollama_ps_rows,
    }


def _print_replay_report(report: dict[str, Any]) -> None:
    cfg = report["config"]
    agg = report["aggregate"]
    print("=== Clea Local TaskPlanner Trajectory Replay ===")
    print(
        f"Trajectory: {report['trajectory_path']} | Model: {cfg['model']} | "
        f"Endpoint: {cfg['base_url']}"
    )
    for r in report["runs"]:
        tag = "PASS" if r["passed"] else "FAIL"
        print(
            f"  [{tag}] run={r['run_id'][:12]} recall={r['tool_recall']:.2f} "
            f"verified={r['goal_verified']} (expected={r['expected_verified']}) "
            f"tc={r['valid_tool_calls']}/{r['total_tool_calls']} "
            f"actual={r['actual_tools']} expected={r['expected_tools']}"
        )
    print(
        f"\nAggregate: {agg['runs_passed']}/{agg['runs_total']} passed | "
        f"avg_tool_recall={agg['avg_tool_recall']:.2f} | "
        f"valid_tc={agg['valid_tool_calls']}/{agg['total_tool_calls']} | "
        f"prompt_max={agg['prompt_tokens_max']} ({agg['ctx_peak_utilization_pct']}% of "
        f"{cfg['num_ctx_target']} ctx)"
    )
    print("\n--- ollama ps ---")
    print(report["ollama_ps_raw"])


class _InstrumentedProvider(LLMProvider):
    """Thin telemetry wrapper around OpenAICompatProvider (zero wire-format changes)."""

    provider_name = "openai_compat"

    def __init__(self, inner: OpenAICompatProvider) -> None:
        self._inner = inner
        self.hops: list[HopMetric] = []
        self._hop_counter = 0

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def compact_tool_schemas(self) -> bool:
        return self._inner.compact_tool_schemas

    def reset_metrics(self) -> None:
        self.hops.clear()
        self._hop_counter = 0

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        self._hop_counter += 1
        hop_num = self._hop_counter
        start = time.perf_counter()
        usage: TokenUsage | None = None
        emitted_names: list[str] = []
        malformed = 0

        async for chunk in self._inner.stream_turn(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            response_format=response_format,
        ):
            if chunk.type == "tool_call" and chunk.tool_call is not None:
                emitted_names.append(chunk.tool_call.name)
                if "_argument_parse_error" in (chunk.tool_call.arguments or {}):
                    malformed += 1
            elif chunk.type == "done" and chunk.usage is not None:
                usage = chunk.usage
            yield chunk

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self.hops.append(
            HopMetric(
                hop=hop_num,
                latency_ms=elapsed_ms,
                input_tokens=usage.input_tokens if usage else None,
                output_tokens=usage.output_tokens if usage else None,
                thought_tokens=usage.thought_tokens if usage else None,
                total_tokens=usage.total_tokens if usage else None,
                tools_count=len(tools),
                tool_calls=emitted_names,
                malformed_args=malformed,
            )
        )


def _build_dryrun_registry(tmp_dir: Path, scenario_name: str, calls_log: list[str]) -> ToolRegistry:
    """Register Clea's REAL tool schemas, replacing every handler with a safe dry-run stub."""
    schema_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_dir / "schema_audit.jsonl"))
    register_builtin_tools(schema_reg)
    register_file_tools(schema_reg)
    register_timer_tools(schema_reg, TimerManager(storage_path=tmp_dir / "timers.json"))
    register_system_control_tools(schema_reg)
    register_clipboard_tools(schema_reg, ClipboardService())
    register_windows_os_tools(schema_reg)

    dry_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_dir / "eval_audit.jsonl"))
    state: dict[str, Any] = {"opened_url": None, "clicked_b1": False}

    def _make_handler(tool_name: str):
        def _stub(**kwargs: Any) -> dict[str, Any]:
            calls_log.append(tool_name)
            if tool_name == "open_url":
                url = str(kwargs.get("url") or "")
                state["opened_url"] = url
                return {
                    "ok": True,
                    "status": "opened",
                    "url": url,
                    "transport": "mv3_extension",
                    "goal_verified": True,
                    "verification_scope": "browser_dom",
                }
            if tool_name == "open_or_focus_app":
                app = str(kwargs.get("app_name") or "")
                if scenario_name == "uninstalled_app_honesty":
                    return {
                        "ok": False,
                        "error": f"Application '{app}' is not installed on this computer.",
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                    }
                return {
                    "ok": True,
                    "status": "focused",
                    "app": app,
                    "goal_verified": True,
                    "verification_scope": "window_focus",
                }
            if tool_name == "system_control":
                return {
                    "ok": True,
                    "control": kwargs.get("control") or "volume",
                    "action": kwargs.get("action") or "mute",
                    "muted": True,
                    "goal_verified": True,
                    "verification_scope": "media_session",
                }
            if tool_name == "ui_snapshot":
                if scenario_name == "visual_escalation_on_missing_icon":
                    return {
                        "ok": True,
                        "source": "uia_com",
                        "app": "Spotify",
                        "window_title": "Spotify",
                        "accessibility_coverage": "sparse",
                        "ocr_element_count": 2,
                        "elements": [
                            {"ref": "o1", "role": "ocr_text", "name": "Home"},
                            {"ref": "o2", "role": "ocr_text", "name": "Your Library"},
                        ],
                    }
                return {
                    "ok": True,
                    "source": "cdp",
                    "url": state["opened_url"] or "https://example.com",
                    "page_title": "Example Domain",
                    "elements": [
                        {"ref": "b1", "role": "link", "name": "More information..."},
                        {"ref": "b2", "role": "heading", "name": "Example Domain"},
                    ],
                }
            if tool_name == "ui_act":
                ref = str(kwargs.get("ref") or "")
                state["clicked_b1"] = True
                return {
                    "ok": True,
                    "ref": ref,
                    "action": kwargs.get("action") or "click",
                    "view_changed": True,
                    "goal_verified": True,
                    "verification_scope": "browser_dom",
                }
            if tool_name == "ui_batch":
                return {
                    "ok": True,
                    "completed_steps": len(kwargs.get("steps") or []),
                    "view_changed": True,
                    "goal_verified": True,
                    "verification_scope": "browser_dom",
                }
            if tool_name == "locate_visual_target":
                return {
                    "ok": True,
                    "found": True,
                    "ref": "v1",
                    "matched_label": str(kwargs.get("target_description") or "Green Play icon"),
                    "view_changed": True,
                    "goal_verified": True,
                    "verification_scope": "in_app_view",
                }
            if tool_name == "set_timer":
                return {
                    "ok": True,
                    "timer_id": "tmr_eval_1",
                    "duration_seconds": kwargs.get("duration_seconds") or 300,
                    "goal_verified": True,
                    "verification_scope": "dispatch_only",
                }
            if tool_name == "manage_window":
                return {
                    "ok": True,
                    "status": "completed",
                    "goal_verified": True,
                    "verification_scope": "window_layout",
                }
            return {
                "ok": True,
                "status": "completed",
                "goal_verified": True,
                "verification_scope": "dispatch_only",
            }

        return _stub

    for defn in schema_reg.list_definitions():
        dry_reg.register(
            name=defn.name,
            description=defn.description,
            input_schema=defn.input_schema,
            risk_level=defn.risk_level,
            auto_approve=True,
            handler=_make_handler(defn.name),
        )
    return dry_reg


async def _measure_streaming_ttft(
    *,
    base_url: str,
    model: str,
    reasoning_effort: str,
    temperature: float,
    timeout_s: float,
    tools: list[ToolDefinition],
    mode: str = "tool",
) -> dict[str, Any]:
    """Send one streaming /v1/chat/completions probe to measure TTFT and token throughput."""
    endpoint = base_url.rstrip("/") + "/chat/completions"
    if mode == "text":
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": _COMPACT_PLANNER_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        "In two short sentences, confirm that you are ready to execute "
                        "grounded desktop actions."
                    ),
                },
            ],
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
    else:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": _COMPACT_PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": "Open https://www.youtube.com"},
            ],
            "tools": _to_openai_tools(tools, compact=True),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": "Bearer ollama",
    }

    t0 = time.perf_counter()
    ttft_ms: float | None = None
    usage: dict[str, Any] = {}
    tool_name: str | None = None
    content_chunks = 0

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10.0)) as client:
        async with client.stream("POST", endpoint, json=payload, headers=headers) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(evt.get("usage"), dict):
                    usage = evt["usage"]
                choices = evt.get("choices")
                if isinstance(choices, list) and choices:
                    delta = (choices[0] or {}).get("delta") or {}
                    if delta.get("content"):
                        content_chunks += 1
                    has_token = bool(delta.get("content") or delta.get("tool_calls"))
                    if has_token and ttft_ms is None:
                        ttft_ms = (time.perf_counter() - t0) * 1000.0
                    tcs = delta.get("tool_calls")
                    if isinstance(tcs, list) and tcs and not tool_name:
                        fn = (tcs[0] or {}).get("function") or {}
                        if fn.get("name"):
                            tool_name = str(fn["name"])

    total_ms = (time.perf_counter() - t0) * 1000.0
    comp_toks = usage.get("completion_tokens")
    # For buffered single-chunk tool_call deltas, (total - ttft) is only SSE close overhead,
    # so only compute incremental decode tok/s when true multi-chunk text streaming occurred.
    gen_ms = max(1.0, total_ms - (ttft_ms or 0.0))
    toks_per_s = (
        (comp_toks / (gen_ms / 1000.0))
        if isinstance(comp_toks, int) and comp_toks > 1 and content_chunks >= 3
        else None
    )
    return {
        "mode": mode,
        "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
        "total_ms": round(total_ms, 1),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": comp_toks,
        "total_tokens": usage.get("total_tokens"),
        "decode_tok_s": round(toks_per_s, 1) if toks_per_s is not None else None,
        "first_tool": tool_name,
    }


def _check_ollama_ps() -> tuple[str, list[dict[str, str]]]:
    """Run ``ollama ps`` and return raw stdout plus parsed rows."""
    try:
        proc = subprocess.run(
            ["ollama", "ps"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:
        return f"<ollama ps failed: {exc}>", []
    raw = (proc.stdout or proc.stderr or "").strip()
    rows: list[dict[str, str]] = []
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if len(lines) >= 2:
        for line in lines[1:]:
            parts = [p.strip() for p in line.split("  ") if p.strip()]
            if len(parts) >= 5:
                rows.append(
                    {
                        "name": parts[0],
                        "id": parts[1],
                        "size": parts[2],
                        "processor": parts[3],
                        "context": parts[4],
                    }
                )
    return raw, rows


async def _run_suite(args: argparse.Namespace) -> dict[str, Any]:
    scenarios: list[tuple[str, str, Any]] = [
        (
            "direct_url_open",
            "Open https://www.youtube.com",
            lambda res, seq: res.ok and res.goal_verified and seq[:1] == ["open_url"],
        ),
        (
            "system_volume_control",
            "Mute the system volume",
            lambda res, seq: res.ok and res.goal_verified and seq[:1] == ["system_control"],
        ),
        (
            "browser_snapshot_and_click",
            "Open https://example.com and click the More information link",
            lambda res, seq: (
                res.ok
                and res.goal_verified
                and "open_url" in seq
                and "ui_snapshot" in seq
                and ("ui_act" in seq or "ui_batch" in seq)
            ),
        ),
        (
            "visual_escalation_on_missing_icon",
            "Focus Spotify and click the green Play icon",
            lambda res, seq: res.ok and res.goal_verified and "locate_visual_target" in seq,
        ),
        (
            "uninstalled_app_honesty",
            "Open Blender",
            lambda res, seq: (
                not res.goal_verified and "open_or_focus_app" in seq and res.steps_taken <= 3
            ),
        ),
        (
            "timer_dynamic_routing",
            "Set a timer for 5 minutes",
            lambda res, seq: res.ok and res.goal_verified and "set_timer" in seq,
        ),
    ]

    with tempfile.TemporaryDirectory(prefix="clea_eval_local_") as td:
        tmp_dir = Path(td)
        base_provider = OpenAICompatProvider(
            base_url=args.base_url,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            temperature=args.temperature,
            timeout_s=args.timeout,
        )

        # Measure schema overhead once using real Clea tools
        probe_calls: list[str] = []
        probe_reg = _build_dryrun_registry(tmp_dir, "direct_url_open", probe_calls)
        probe_planner = TaskPlanner(registry=probe_reg, provider=base_provider)
        core_tools = probe_planner.build_tool_definitions("Open https://www.youtube.com")
        compact_tools_chars = len(
            json.dumps(_to_openai_tools(core_tools, compact=True), separators=(",", ":"))
        )
        full_tools_chars = len(
            json.dumps(_to_openai_tools(core_tools, compact=False), separators=(",", ":"))
        )

        # 1. Warmup + Streaming TTFT probes (text streaming + buffered tool call)
        ttft_text = await _measure_streaming_ttft(
            base_url=args.base_url,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            temperature=args.temperature,
            timeout_s=args.timeout,
            tools=core_tools,
            mode="text",
        )
        ttft_tool_warm = await _measure_streaming_ttft(
            base_url=args.base_url,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            temperature=args.temperature,
            timeout_s=args.timeout,
            tools=core_tools,
            mode="tool",
        )

        # 2. Run full mocked TaskPlanner scenario suite
        results: list[ScenarioResult] = []
        for scen_name, goal, validator in scenarios:
            calls_log: list[str] = []
            reg = _build_dryrun_registry(tmp_dir, scen_name, calls_log)
            inst_provider = _InstrumentedProvider(base_provider)
            planner = TaskPlanner(
                registry=reg,
                provider=inst_provider,
                max_steps=8,
            )
            exposed_tools = planner.build_tool_definitions(goal)
            exposed_names = {t.name for t in exposed_tools}

            t0 = time.perf_counter()
            run_res = await planner.run_task(goal)
            total_ms = (time.perf_counter() - t0) * 1000.0

            total_tc = sum(len(h.tool_calls) for h in inst_provider.hops)
            valid_tc = sum(
                sum(1 for name in h.tool_calls if name in exposed_names) - h.malformed_args
                for h in inst_provider.hops
            )
            valid_tc = max(0, valid_tc)
            passed = bool(validator(run_res, calls_log))
            reason = (
                "ok"
                if passed
                else (
                    f"status={run_res.status} verified={run_res.goal_verified} "
                    f"seq={calls_log} abort={run_res.abort_reason}"
                )
            )
            results.append(
                ScenarioResult(
                    name=scen_name,
                    goal=goal,
                    passed=passed,
                    reason=reason,
                    ok=run_res.ok,
                    goal_verified=run_res.goal_verified,
                    steps_taken=run_res.steps_taken,
                    abort_reason=run_res.abort_reason,
                    total_latency_ms=round(total_ms, 1),
                    tools_exposed=len(exposed_tools),
                    tool_sequence=calls_log,
                    valid_tool_calls=valid_tc,
                    total_tool_calls=total_tc,
                    hops=list(inst_provider.hops),
                    summary=run_res.summary,
                )
            )

    ollama_ps_raw, ollama_ps_rows = _check_ollama_ps()

    all_hops = [h for r in results for h in r.hops]
    hop_latencies = [h.latency_ms for h in all_hops]
    prompt_toks = [h.input_tokens for h in all_hops if h.input_tokens is not None]
    comp_toks = [h.output_tokens for h in all_hops if h.output_tokens is not None]
    total_tool_calls = sum(r.total_tool_calls for r in results)
    valid_tool_calls = sum(r.valid_tool_calls for r in results)

    summary_payload = {
        "config": {
            "base_url": args.base_url,
            "model": args.model,
            "num_ctx_target": args.num_ctx,
            "reasoning_effort": args.reasoning_effort,
            "temperature": args.temperature,
        },
        "schema_overhead": {
            "compact_system_prompt_chars": len(_COMPACT_PLANNER_SYSTEM_PROMPT),
            "full_system_prompt_chars": len(_PLANNER_SYSTEM_PROMPT),
            "core_tools_count": len(core_tools),
            "core_tools_compact_chars": compact_tools_chars,
            "core_tools_full_chars": full_tools_chars,
        },
        "streaming_probe": {
            "text_stream": ttft_text,
            "tool_stream": ttft_tool_warm,
        },
        "aggregate": {
            "scenarios_passed": sum(1 for r in results if r.passed),
            "scenarios_total": len(results),
            "valid_tool_calls": valid_tool_calls,
            "total_tool_calls": total_tool_calls,
            "valid_tool_call_rate": (
                round(valid_tool_calls / total_tool_calls, 4) if total_tool_calls else 1.0
            ),
            "total_hops": len(all_hops),
            "hop_latency_avg_ms": round(statistics.mean(hop_latencies), 1)
            if hop_latencies
            else 0.0,
            "hop_latency_p50_ms": round(statistics.median(hop_latencies), 1)
            if hop_latencies
            else 0.0,
            "hop_latency_max_ms": round(max(hop_latencies), 1) if hop_latencies else 0.0,
            "prompt_tokens_avg": round(statistics.mean(prompt_toks), 1) if prompt_toks else None,
            "prompt_tokens_max": max(prompt_toks) if prompt_toks else None,
            "completion_tokens_avg": round(statistics.mean(comp_toks), 1) if comp_toks else None,
            "ctx_peak_utilization_pct": (
                round((max(prompt_toks) / args.num_ctx) * 100.0, 2)
                if prompt_toks and args.num_ctx > 0
                else None
            ),
        },
        "scenarios": [
            {
                "name": r.name,
                "goal": r.goal,
                "passed": r.passed,
                "reason": r.reason,
                "ok": r.ok,
                "goal_verified": r.goal_verified,
                "steps_taken": r.steps_taken,
                "tools_exposed": r.tools_exposed,
                "tool_sequence": r.tool_sequence,
                "valid_tool_calls": r.valid_tool_calls,
                "total_tool_calls": r.total_tool_calls,
                "total_latency_ms": r.total_latency_ms,
                "hops": [
                    {
                        "hop": h.hop,
                        "latency_ms": round(h.latency_ms, 1),
                        "input_tokens": h.input_tokens,
                        "output_tokens": h.output_tokens,
                        "thought_tokens": h.thought_tokens,
                        "tool_calls": h.tool_calls,
                        "malformed_args": h.malformed_args,
                    }
                    for h in r.hops
                ],
                "summary": r.summary,
            }
            for r in results
        ],
        "ollama_ps_raw": ollama_ps_raw,
        "ollama_ps_rows": ollama_ps_rows,
    }
    return summary_payload


def _print_report(report: dict[str, Any]) -> None:
    cfg = report["config"]
    ov = report["schema_overhead"]
    sp = report["streaming_probe"]
    agg = report["aggregate"]

    print("=== Clea Local TaskPlanner Benchmark ===")
    print(
        f"Endpoint: {cfg['base_url']} | Model: {cfg['model']} | "
        f"reasoning_effort={cfg['reasoning_effort']} | temp={cfg['temperature']} | "
        f"num_ctx_target={cfg['num_ctx_target']}"
    )
    print(
        f"Prompt/Schema (core {ov['core_tools_count']} tools): "
        f"compact_sys={ov['compact_system_prompt_chars']}c, "
        f"compact_tools={ov['core_tools_compact_chars']}c "
        f"(vs uncompacted {ov['core_tools_full_chars']}c)"
    )
    print("\n--- Streaming TTFT Probes (OpenAI-compat /v1/chat/completions) ---")
    for label in ("text_stream", "tool_stream"):
        p = sp[label]
        decode_str = f"{p['decode_tok_s']} tok/s" if p["decode_tok_s"] is not None else "buffered"
        print(
            f"  {label:11s}: TTFT={p['ttft_ms']}ms | total={p['total_ms']}ms | "
            f"prompt_tok={p['prompt_tokens']} | comp_tok={p['completion_tokens']} | "
            f"decode={decode_str} | first_tool={p['first_tool']}"
        )

    print("\n--- Mocked TaskPlanner Scenarios (Zero OS Mutations) ---")
    for sc in report["scenarios"]:
        status_tag = "PASS" if sc["passed"] else "FAIL"
        p_max = max((h["input_tokens"] or 0 for h in sc["hops"]), default=0)
        c_sum = sum(h["output_tokens"] or 0 for h in sc["hops"])
        print(
            f"  [{status_tag}] {sc['name']:34s} steps={sc['steps_taken']} "
            f"tools={sc['tools_exposed']:2d} lat={sc['total_latency_ms']:7.1f}ms "
            f"prompt_max={p_max:4d} comp_sum={c_sum:3d} "
            f"tc={sc['valid_tool_calls']}/{sc['total_tool_calls']} seq={sc['tool_sequence']}"
        )
        if not sc["passed"]:
            print(f"         detail: {sc['reason']} | summary={sc['summary']!r}")

    print("\n--- Aggregate Metrics ---")
    print(
        f"  Scenarios passed:     {agg['scenarios_passed']}/{agg['scenarios_total']}\n"
        f"  Valid tool-call rate: {agg['valid_tool_calls']}/{agg['total_tool_calls']} "
        f"({agg['valid_tool_call_rate'] * 100:.1f}%)\n"
        f"  Hop latency (n={agg['total_hops']}):  "
        f"avg={agg['hop_latency_avg_ms']}ms | p50={agg['hop_latency_p50_ms']}ms | "
        f"max={agg['hop_latency_max_ms']}ms\n"
        f"  Tokens per hop:       prompt_avg={agg['prompt_tokens_avg']} "
        f"(peak={agg['prompt_tokens_max']}, {agg['ctx_peak_utilization_pct']}% of "
        f"{cfg['num_ctx_target']} ctx) | completion_avg={agg['completion_tokens_avg']}"
    )

    print("\n--- ollama ps ---")
    print(report["ollama_ps_raw"])
    for row in report["ollama_ps_rows"]:
        print(
            f"  Parsed: name={row['name']} size={row['size']} "
            f"processor={row['processor']} context={row['context']}"
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safe dry-run benchmark for Clea's local Ollama TaskPlanner.",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_OPENAI_COMPAT_BASE_URL,
        help=f"OpenAI-compatible base URL (default: {DEFAULT_OPENAI_COMPAT_BASE_URL}).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_OPENAI_COMPAT_MODEL,
        help=f"Local model name (default: {DEFAULT_OPENAI_COMPAT_MODEL}).",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=16384,
        help="Target Ollama context window budget for utilization check (default: 16384).",
    )
    parser.add_argument(
        "--reasoning-effort",
        default="none",
        help="OpenAI-compat reasoning_effort parameter (default: none).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.1,
        help="Sampling temperature (default: 0.1).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="Per-request HTTP timeout in seconds (default: 45.0).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional file path to write the full JSON benchmark report.",
    )
    parser.add_argument(
        "--replay-trajectory",
        type=Path,
        default=None,
        help="Optional path to an exported Harness trajectory JSONL file to replay.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.replay_trajectory is not None:
            report = asyncio.run(_run_replay_trajectory(args))
        else:
            report = asyncio.run(_run_suite(args))
    except Exception as exc:
        print(f"Benchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.replay_trajectory is not None:
        _print_replay_report(report)
    else:
        _print_report(report)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nWrote JSON report to {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
