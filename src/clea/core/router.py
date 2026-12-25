"""Local-first ModelRouter enforcing 16K context ceiling, escalation triggers, and cloud caps."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

LOCAL_CONTEXT_WINDOW_TOKENS = 16_384
LOCAL_PROMPT_CEILING_TOKENS = 12_288  # 75% of 16,384
DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN = 100_000
DEFAULT_CLOUD_DAILY_TOKEN_BUDGET = 1_000_000
DEFAULT_CLOUD_SOFT_WARN_RATIO = 0.8

RoutingMode = Literal["local_first", "local_only", "cloud"]
RouteTarget = Literal["local", "cloud"]
ProviderRouteKind = Literal["openai_compat", "gemini"]
EscalationTrigger = Literal[
    "explicit_cloud_mode",
    "user_override",
    "vision_image",
    "vision_grounding_tool",
    "context_overflow",
    "local_noops",
    "local_malformed_args",
    "local_length_limit",
    "local_unavailable",
]

_VALID_ROUTING_MODES: frozenset[str] = frozenset({"local_first", "local_only", "cloud"})

# Concise action-oriented verb/noun patterns identifying desktop operator goals
# eligible for local-first TaskPlanner dispatch from Chat.
_DESKTOP_ACTION_PREFIX_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?("
    r"open|launch|focus|switch\s+to|go\s+to|navigate\s+to|visit|"
    r"click|press|scroll|type|"
    r"mute|unmute|pause|resume|play|stop|skip|next\s+track|previous\s+track|"
    r"set\s+(?:the\s+)?(?:volume|brightness|"
    r"a?\s*(?:\d+\s*[- ]?(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours)\s+)?(?:timer|reminder))|"
    r"turn\s+(?:up|down)\s+(?:the\s+)?(?:volume|brightness)|"
    r"turn\s+(?:the\s+)?(?:volume|brightness)\s+(?:up|down)|"
    r"(?:raise|lower|increase|decrease)\s+(?:the\s+)?(?:volume|brightness)|"
    r"maximize|minimize|restore|snap|close|"
    r"switch\s+theme|(?:switch|toggle|enable|disable|turn\s+(?:on|off))\s+(?:the\s+)?(?:dark|light)\s+mode"
    r")\b",
    re.IGNORECASE,
)

# Conversational / analytical / multi-file reasoning patterns that should stay on chat LLM.
_NON_OPERATOR_CHAT_RE = re.compile(
    r"\b("
    r"explain|why|how\s+does|what\s+is|who\s+is|compare|summarize|write\s+an?\s+essay|"
    r"debug\s+this|review\s+this|refactor|implement|architecture|translate|poem|story|"
    r"what\s+did\s+we\s+talk|remember\s+that|forget\s+that|look\s+at\s+my\s+screen|"
    r"what(?:'s|\s+is)\s+on\s+my\s+(?:screen|clipboard\s+image)"
    r")\b",
    re.IGNORECASE,
)


class CloudBudgetSnapshot(BaseModel):
    """Current per-run and UTC-daily cloud token consumption snapshot."""

    run_id: str
    run_input_tokens: int
    run_output_tokens: int
    run_cap_input_tokens: int
    daily_total_tokens: int
    daily_cap_tokens: int
    soft_warning: bool
    hard_cap_reached: bool
    day_utc: str


class RoutingDecision(BaseModel):
    """Deterministic decision returned by ``ModelRouter.decide``."""

    route: RouteTarget
    provider_kind: ProviderRouteKind
    reason: str
    escalation_trigger: EscalationTrigger | None = None
    estimated_prompt_tokens: int = 0
    prompt_ceiling_tokens: int = LOCAL_PROMPT_CEILING_TOKENS
    cloud_budget_allowed: bool = True
    cloud_budget_warning: bool = False
    blocked_reason: str | None = None


class CloudBudgetTracker:
    """Thread-safe tracker enforcing per-run and daily cloud token budget caps."""

    def __init__(
        self,
        *,
        max_input_tokens_per_run: int = DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN,
        daily_token_budget: int = DEFAULT_CLOUD_DAILY_TOKEN_BUDGET,
        soft_warn_ratio: float = DEFAULT_CLOUD_SOFT_WARN_RATIO,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.max_input_tokens_per_run = max(0, int(max_input_tokens_per_run))
        self.daily_token_budget = max(0, int(daily_token_budget))
        self.soft_warn_ratio = max(0.0, min(1.0, float(soft_warn_ratio)))
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._day_utc = self._current_day()
        self._daily_total_tokens = 0
        self._run_input: dict[str, int] = {}
        self._run_output: dict[str, int] = {}

    def _current_day(self) -> str:
        return self._clock().astimezone(UTC).date().isoformat()

    def _roll_day_locked(self) -> None:
        today = self._current_day()
        if today != self._day_utc:
            self._day_utc = today
            self._daily_total_tokens = 0

    def reset_run(self, run_id: str) -> None:
        with self._lock:
            self._run_input.pop(run_id, None)
            self._run_output.pop(run_id, None)

    def check(
        self,
        run_id: str,
        *,
        estimated_input_tokens: int = 0,
    ) -> tuple[bool, bool, str | None]:
        """Return ``(allowed, soft_warning, block_reason)`` for a prospective cloud call."""
        est = max(0, int(estimated_input_tokens))
        with self._lock:
            self._roll_day_locked()
            run_in = self._run_input.get(run_id, 0)
            projected_run = run_in + est
            projected_daily = self._daily_total_tokens + est

            if self.max_input_tokens_per_run > 0 and projected_run > self.max_input_tokens_per_run:
                return (
                    False,
                    True,
                    (
                        f"Per-run cloud input token cap exceeded "
                        f"({projected_run} > {self.max_input_tokens_per_run})."
                    ),
                )
            if self.daily_token_budget > 0 and projected_daily > self.daily_token_budget:
                return (
                    False,
                    True,
                    (
                        f"Daily cloud token budget exceeded "
                        f"({projected_daily} > {self.daily_token_budget})."
                    ),
                )

            soft_warn = False
            if self.max_input_tokens_per_run > 0 and (
                projected_run >= self.max_input_tokens_per_run * self.soft_warn_ratio
            ):
                soft_warn = True
            if self.daily_token_budget > 0 and (
                projected_daily >= self.daily_token_budget * self.soft_warn_ratio
            ):
                soft_warn = True
            return (True, soft_warn, None)

    def record(
        self,
        run_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> CloudBudgetSnapshot:
        """Record actual cloud token usage and return the updated budget snapshot."""
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        with self._lock:
            self._roll_day_locked()
            self._run_input[run_id] = self._run_input.get(run_id, 0) + in_tok
            self._run_output[run_id] = self._run_output.get(run_id, 0) + out_tok
            self._daily_total_tokens += in_tok + out_tok
            return self._snapshot_locked(run_id)

    def snapshot(self, run_id: str) -> CloudBudgetSnapshot:
        with self._lock:
            self._roll_day_locked()
            return self._snapshot_locked(run_id)

    def _snapshot_locked(self, run_id: str) -> CloudBudgetSnapshot:
        run_in = self._run_input.get(run_id, 0)
        run_out = self._run_output.get(run_id, 0)
        hard_cap = (
            self.max_input_tokens_per_run > 0 and run_in >= self.max_input_tokens_per_run
        ) or (self.daily_token_budget > 0 and self._daily_total_tokens >= self.daily_token_budget)
        soft_warn = hard_cap or (
            (
                self.max_input_tokens_per_run > 0
                and run_in >= self.max_input_tokens_per_run * self.soft_warn_ratio
            )
            or (
                self.daily_token_budget > 0
                and self._daily_total_tokens >= self.daily_token_budget * self.soft_warn_ratio
            )
        )
        return CloudBudgetSnapshot(
            run_id=run_id,
            run_input_tokens=run_in,
            run_output_tokens=run_out,
            run_cap_input_tokens=self.max_input_tokens_per_run,
            daily_total_tokens=self._daily_total_tokens,
            daily_cap_tokens=self.daily_token_budget,
            soft_warning=soft_warn,
            hard_cap_reached=hard_cap,
            day_utc=self._day_utc,
        )


def is_desktop_operator_goal(goal: str, *, has_image: bool = False) -> bool:
    """Return True if *goal* is a concise desktop/browser/system action suited for TaskPlanner."""
    if has_image:
        return False
    cleaned = (goal or "").strip()
    if not cleaned or len(cleaned) > 280:
        return False
    if "\n" in cleaned or "```" in cleaned:
        return False
    if _NON_OPERATOR_CHAT_RE.search(cleaned):
        return False
    return bool(_DESKTOP_ACTION_PREFIX_RE.search(cleaned))


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _parse_routing_mode_env(name: str = "CLEA_ROUTING_MODE") -> RoutingMode:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return "local_first"
    if raw in _VALID_ROUTING_MODES:
        return raw  # type: ignore[return-value]
    return "local_first"


class ModelRouter:
    """Routes hops between local ``qwen3.5:4b`` and cloud Gemini with deterministic guards."""

    def __init__(
        self,
        *,
        routing_mode: RoutingMode = "local_first",
        local_prompt_ceiling: int = LOCAL_PROMPT_CEILING_TOKENS,
        local_context_window: int = LOCAL_CONTEXT_WINDOW_TOKENS,
        max_input_tokens_per_run: int = DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN,
        daily_token_budget: int = DEFAULT_CLOUD_DAILY_TOKEN_BUDGET,
        budget_tracker: CloudBudgetTracker | None = None,
    ) -> None:
        self.routing_mode: RoutingMode = routing_mode
        self.local_context_window = max(1, int(local_context_window))
        # Never allow configured ceiling to exceed the 12,288 / 16,384 (75%) invariant.
        self.local_prompt_ceiling = min(
            max(1, int(local_prompt_ceiling)),
            int(self.local_context_window * 0.75),
        )
        self.budget = budget_tracker or CloudBudgetTracker(
            max_input_tokens_per_run=max_input_tokens_per_run,
            daily_token_budget=daily_token_budget,
        )

    @classmethod
    def from_env(cls, *, budget_tracker: CloudBudgetTracker | None = None) -> ModelRouter:
        """Construct a ``ModelRouter`` from Clea environment configuration."""
        return cls(
            routing_mode=_parse_routing_mode_env(),
            max_input_tokens_per_run=_parse_int_env(
                "CLEA_CLOUD_MAX_INPUT_TOKENS_PER_RUN",
                DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN,
            ),
            daily_token_budget=_parse_int_env(
                "CLEA_CLOUD_DAILY_TOKEN_BUDGET",
                DEFAULT_CLOUD_DAILY_TOKEN_BUDGET,
            ),
            budget_tracker=budget_tracker,
        )

    def _detect_escalation_trigger(
        self,
        *,
        has_image: bool,
        uses_vision_tool: bool,
        estimated_prompt_tokens: int,
        consecutive_noops: int,
        consecutive_malformed_args: int,
        length_finish_count: int,
        local_unavailable: bool,
        force_cloud: bool,
    ) -> tuple[EscalationTrigger | None, str]:
        if force_cloud:
            return ("user_override", "Explicit cloud override requested.")
        if self.routing_mode == "cloud":
            return ("explicit_cloud_mode", "CLEA_ROUTING_MODE=cloud.")
        if has_image:
            return ("vision_image", "Request includes image bytes requiring multimodal model.")
        if uses_vision_tool:
            return (
                "vision_grounding_tool",
                "Tier 3b visual grounding / screen inspection requires cloud vision.",
            )
        if estimated_prompt_tokens > self.local_prompt_ceiling:
            return (
                "context_overflow",
                (
                    f"Prompt ({estimated_prompt_tokens} tok) exceeds local ceiling "
                    f"({self.local_prompt_ceiling}/{self.local_context_window} tok)."
                ),
            )
        if local_unavailable:
            return ("local_unavailable", "Local Ollama endpoint is unavailable.")
        if consecutive_noops >= 2:
            return ("local_noops", f"Local model hit {consecutive_noops} consecutive no-ops.")
        if consecutive_malformed_args >= 2:
            return (
                "local_malformed_args",
                f"Local model emitted {consecutive_malformed_args} consecutive "
                "malformed tool args.",
            )
        if length_finish_count >= 2:
            return (
                "local_length_limit",
                f"Local model hit finish_reason='length' {length_finish_count} times.",
            )
        return (None, "Eligible for local-first qwen3.5:4b execution.")

    def decide(
        self,
        *,
        run_id: str = "default",
        estimated_prompt_tokens: int = 0,
        has_image: bool = False,
        uses_vision_tool: bool = False,
        consecutive_noops: int = 0,
        consecutive_malformed_args: int = 0,
        length_finish_count: int = 0,
        local_unavailable: bool = False,
        force_cloud: bool = False,
        local_available: bool = True,
    ) -> RoutingDecision:
        """Select local vs. cloud route with deterministic triggers and budget enforcement."""
        trigger, reason = self._detect_escalation_trigger(
            has_image=has_image,
            uses_vision_tool=uses_vision_tool,
            estimated_prompt_tokens=estimated_prompt_tokens,
            consecutive_noops=consecutive_noops,
            consecutive_malformed_args=consecutive_malformed_args,
            length_finish_count=length_finish_count,
            local_unavailable=local_unavailable or not local_available,
            force_cloud=force_cloud,
        )

        # local_only mode fails closed rather than silently escalating to Gemini.
        if self.routing_mode == "local_only":
            if trigger is not None:
                return RoutingDecision(
                    route="local",
                    provider_kind="openai_compat",
                    reason=f"local_only mode blocked cloud escalation ({reason})",
                    escalation_trigger=trigger,
                    estimated_prompt_tokens=estimated_prompt_tokens,
                    prompt_ceiling_tokens=self.local_prompt_ceiling,
                    cloud_budget_allowed=False,
                    cloud_budget_warning=False,
                    blocked_reason=f"Cloud escalation blocked by local_only mode: {reason}",
                )
            return RoutingDecision(
                route="local",
                provider_kind="openai_compat",
                reason="local_only mode routing to local qwen3.5:4b.",
                estimated_prompt_tokens=estimated_prompt_tokens,
                prompt_ceiling_tokens=self.local_prompt_ceiling,
            )

        if trigger is None:
            return RoutingDecision(
                route="local",
                provider_kind="openai_compat",
                reason=reason,
                estimated_prompt_tokens=estimated_prompt_tokens,
                prompt_ceiling_tokens=self.local_prompt_ceiling,
            )

        allowed, soft_warn, block_reason = self.budget.check(
            run_id,
            estimated_input_tokens=estimated_prompt_tokens,
        )
        return RoutingDecision(
            route="cloud",
            provider_kind="gemini",
            reason=reason,
            escalation_trigger=trigger,
            estimated_prompt_tokens=estimated_prompt_tokens,
            prompt_ceiling_tokens=self.local_prompt_ceiling,
            cloud_budget_allowed=allowed,
            cloud_budget_warning=soft_warn,
            blocked_reason=block_reason,
        )

    def record_cloud_usage(
        self,
        run_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> CloudBudgetSnapshot:
        """Record actual cloud tokens used for *run_id*."""
        return self.budget.record(
            run_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
