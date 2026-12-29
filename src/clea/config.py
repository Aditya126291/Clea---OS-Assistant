"""Environment-driven backend configuration for TaskPlanner, consolidation, and Gemini retries."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

from clea.providers.base import LLMProvider
from clea.providers.gemini import DEFAULT_GEMINI_MODEL, GeminiProvider
from clea.providers.openai_compat import (
    DEFAULT_OPENAI_COMPAT_BASE_URL,
    DEFAULT_OPENAI_COMPAT_MODEL,
    DEFAULT_OPENAI_COMPAT_TIMEOUT_S,
    OpenAICompatProvider,
    is_localhost_url,
)

PlannerProviderKind = Literal["gemini", "openai_compat"]
ConsolidationProviderKind = Literal["default", "gemini", "openai_compat"]
RoutingMode = Literal["local_first", "local_only", "cloud"]
ThinkingLevel = Literal["minimal", "low", "medium", "high"]

DEFAULT_GEMINI_FIRST_EVENT_TIMEOUT_S = 20.0
DEFAULT_ROUTING_MODE: RoutingMode = "local_first"
DEFAULT_CHAT_DYNAMIC_TOOLS = True
DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN = 100_000
DEFAULT_CLOUD_DAILY_TOKEN_BUDGET = 1_000_000
DEFAULT_COMMANDER_MAX_STEPS = 15
DEFAULT_HARNESS_MAX_STEPS = 35
DEFAULT_CHAT_MAX_OUTPUT_TOKENS = 8192
MIN_CHAT_MAX_OUTPUT_TOKENS = 4096

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_VALID_ROUTING_MODES = frozenset({"local_first", "local_only", "cloud"})
_OPENAI_COMPAT_ALIASES = frozenset({"openai_compat", "openai-compat", "openai", "ollama"})
_VALID_THINKING_LEVELS: frozenset[str] = frozenset({"minimal", "low", "medium", "high"})
_THINKING_LEVEL_ALIASES: dict[str, ThinkingLevel] = {
    "none": "minimal",
    "minimal": "minimal",
    "min": "minimal",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}
_GREETING_ONLY_RE = re.compile(
    r"^\s*(?:hey|hi|hello|yo|sup|howdy|good\s+(?:morning|afternoon|evening|night)|"
    r"thanks?(?:\s+you)?|thank\s+you|thx|ty|ok(?:ay)?|cool|nice|great|got\s+it|"
    r"ping|test|clea)(?:[\s,!?.]*)(?:clea[\s,!?.]*)?$",
    re.IGNORECASE,
)
_COMPLEX_THINKING_RE = re.compile(
    r"\b(?:debug|diagnose|root\s+cause|race\s+condition|deadlock|memory\s+leak|"
    r"refactor|architect(?:ure)?|design\s+plan|migration\s+plan|deep\s+dive|"
    r"step[- ]by[- ]step\s+plan|stack\s*trace|traceback|regression|audit\s+the\s+codebase|"
    r"comprehensive\s+review|benchmark|profil(?:e|ing)|security\s+review|"
    r"multi[- ]step\s+plan|plan\s+out|compare\s+trade[- ]?offs)\b",
    re.IGNORECASE,
)
_SIMPLE_QA_RE = re.compile(
    r"^\s*(?:what(?:'s|\s+is|\s+are)|who(?:'s|\s+is|\s+are)|when(?:'s|\s+is|\s+was)|"
    r"where(?:'s|\s+is|\s+are)|define|how\s+many|convert\s+\d)\b",
    re.IGNORECASE,
)


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _env_bool(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUTHY_ENV_VALUES:
        return True
    if raw in _FALSY_ENV_VALUES:
        return False
    return default


def _parse_optional_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_optional_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _normalize_provider_kind(raw: str, *, env_name: str) -> PlannerProviderKind:
    cleaned = raw.strip().lower()
    if cleaned == "gemini":
        return "gemini"
    if cleaned in _OPENAI_COMPAT_ALIASES:
        return "openai_compat"
    raise ValueError(f"Unsupported {env_name}={raw!r}. Expected 'gemini' or 'openai_compat'.")


@dataclass(frozen=True, slots=True)
class PlannerBackendConfig:
    """Resolved provider configuration for ``TaskPlanner``."""

    provider: PlannerProviderKind
    model: str
    base_url: str | None = None
    api_key: str | None = None
    reasoning_effort: str | None = None
    timeout_s: float = DEFAULT_OPENAI_COMPAT_TIMEOUT_S
    explicit_timeout_s: float | None = None
    temperature: float | None = None


@dataclass(frozen=True, slots=True)
class ConsolidationBackendConfig:
    """Resolved provider configuration for background memory consolidation."""

    use_planner: bool = False
    provider: ConsolidationProviderKind = "default"
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    reasoning_effort: str | None = None
    timeout_s: float = DEFAULT_OPENAI_COMPAT_TIMEOUT_S
    explicit_timeout_s: float | None = None
    temperature: float | None = None


@dataclass(frozen=True, slots=True)
class RoutingConfig:
    """Resolved local-first routing, dynamic-tool filtering, and cloud budget settings."""

    routing_mode: RoutingMode = DEFAULT_ROUTING_MODE
    chat_dynamic_tools: bool = DEFAULT_CHAT_DYNAMIC_TOOLS
    cloud_max_input_tokens_per_run: int = DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN
    cloud_daily_token_budget: int = DEFAULT_CLOUD_DAILY_TOKEN_BUDGET


@dataclass(frozen=True, slots=True)
class StepBudgetConfig:
    """Resolved default step budgets for TaskPlanner commander and harness runs."""

    commander_max_steps: int = DEFAULT_COMMANDER_MAX_STEPS
    harness_max_steps: int = DEFAULT_HARNESS_MAX_STEPS


@dataclass(frozen=True, slots=True)
class ThinkingLevelConfig:
    """Resolved per-mode Gemini thinking_level defaults (configurable via env)."""

    simple: ThinkingLevel = "minimal"
    chat: ThinkingLevel = "low"
    commander: ThinkingLevel = "medium"
    complex: ThinkingLevel = "high"


def normalize_thinking_level(raw: str | None) -> ThinkingLevel | None:
    """Normalize an optional thinking_level / reasoning_effort value for Gemini."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return _THINKING_LEVEL_ALIASES.get(cleaned)


def load_thinking_level_config() -> ThinkingLevelConfig:
    """Load per-mode Gemini thinking levels from ``CLEA_THINKING_LEVEL_*`` env vars."""
    global_override = normalize_thinking_level(os.environ.get("CLEA_THINKING_LEVEL"))

    def _resolve(env_name: str, default: ThinkingLevel) -> ThinkingLevel:
        explicit = normalize_thinking_level(os.environ.get(env_name))
        if explicit is not None:
            return explicit
        if global_override is not None:
            return global_override
        return default

    return ThinkingLevelConfig(
        simple=_resolve("CLEA_THINKING_LEVEL_SIMPLE", "minimal"),
        chat=_resolve("CLEA_THINKING_LEVEL_CHAT", "low"),
        commander=_resolve("CLEA_THINKING_LEVEL_COMMANDER", "medium"),
        complex=_resolve("CLEA_THINKING_LEVEL_COMPLEX", "high"),
    )


def select_thinking_level_for_turn(
    *,
    user_text: str,
    source: str = "chat",
    is_commander: bool = False,
    has_image: bool = False,
) -> ThinkingLevel:
    """Choose an adaptive Gemini ``thinking_level`` based on turn mode and complexity."""
    cfg = load_thinking_level_config()
    text = (user_text or "").strip()
    if not has_image and text and len(text) <= 48 and _GREETING_ONLY_RE.match(text):
        return cfg.simple
    if _COMPLEX_THINKING_RE.search(text):
        return cfg.complex
    if is_commander or source == "harness_commander":
        return cfg.commander
    if not has_image and len(text) <= 120 and _SIMPLE_QA_RE.search(text):
        return cfg.chat
    return cfg.chat


def load_max_output_tokens() -> int:
    """Resolve chat/commander max_output_tokens (always at least 4096)."""
    val = _parse_optional_int("CLEA_MAX_OUTPUT_TOKENS")
    if val is None:
        return DEFAULT_CHAT_MAX_OUTPUT_TOKENS
    return max(MIN_CHAT_MAX_OUTPUT_TOKENS, val)


def load_commander_max_steps() -> int:
    """Resolve commander step budget from ``CLEA_COMMANDER_MAX_STEPS`` (default 15, >= 1)."""
    val = _parse_optional_int("CLEA_COMMANDER_MAX_STEPS")
    return max(1, val) if val is not None else DEFAULT_COMMANDER_MAX_STEPS


def load_harness_max_steps() -> int:
    """Resolve harness step budget from ``CLEA_HARNESS_MAX_STEPS`` (default 35, >= 1)."""
    val = _parse_optional_int("CLEA_HARNESS_MAX_STEPS")
    return max(1, val) if val is not None else DEFAULT_HARNESS_MAX_STEPS


def load_step_budget_config() -> StepBudgetConfig:
    """Load resolved commander and harness step budgets from environment variables."""
    return StepBudgetConfig(
        commander_max_steps=load_commander_max_steps(),
        harness_max_steps=load_harness_max_steps(),
    )


def load_routing_config() -> RoutingConfig:
    """Load ``ModelRouter`` and dynamic tool filtering settings from env."""
    raw_mode = os.environ.get("CLEA_ROUTING_MODE", "").strip().lower()
    routing_mode: RoutingMode = (
        raw_mode  # type: ignore[assignment]
        if raw_mode in _VALID_ROUTING_MODES
        else DEFAULT_ROUTING_MODE
    )
    chat_dynamic_tools = _env_bool(
        "CLEA_CHAT_DYNAMIC_TOOLS",
        default=DEFAULT_CHAT_DYNAMIC_TOOLS,
    )
    max_per_run = _parse_optional_int("CLEA_CLOUD_MAX_INPUT_TOKENS_PER_RUN")
    daily_budget = _parse_optional_int("CLEA_CLOUD_DAILY_TOKEN_BUDGET")
    return RoutingConfig(
        routing_mode=routing_mode,
        chat_dynamic_tools=chat_dynamic_tools,
        cloud_max_input_tokens_per_run=(
            max(0, max_per_run)
            if max_per_run is not None
            else DEFAULT_CLOUD_MAX_INPUT_TOKENS_PER_RUN
        ),
        cloud_daily_token_budget=(
            max(0, daily_budget) if daily_budget is not None else DEFAULT_CLOUD_DAILY_TOKEN_BUDGET
        ),
    )


def resolve_gemini_first_event_timeout_s(explicit: float | None = None) -> float:
    """Resolve Gemini first-event timeout (explicit -> new env -> legacy env -> 20.0s)."""
    if explicit is not None:
        return max(0.05, float(explicit))
    for env_name in ("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", "CLEA_FIRST_EVENT_TIMEOUT"):
        val = _parse_optional_float(env_name)
        if val is not None:
            return max(0.05, val)
    return DEFAULT_GEMINI_FIRST_EVENT_TIMEOUT_S


def load_planner_config(*, model: str | None = None) -> PlannerBackendConfig:
    """Load ``TaskPlanner`` backend configuration from environment variables.

    Defaults cleanly to Gemini when neither ``CLEA_PLANNER_PROVIDER`` nor
    ``CLEA_PLANNER_BASE_URL`` is configured. Automatically selects
    ``openai_compat`` when ``CLEA_PLANNER_BASE_URL`` is set without an explicit
    provider override.
    """
    raw_provider = os.environ.get("CLEA_PLANNER_PROVIDER", "").strip()
    raw_base_url = os.environ.get("CLEA_PLANNER_BASE_URL", "").strip()

    if raw_provider:
        provider_kind = _normalize_provider_kind(raw_provider, env_name="CLEA_PLANNER_PROVIDER")
    elif raw_base_url:
        provider_kind = "openai_compat"
    else:
        provider_kind = "gemini"

    explicit_model = model.strip() if isinstance(model, str) and model.strip() else ""
    env_model = os.environ.get("CLEA_PLANNER_MODEL", "").strip()

    if provider_kind == "openai_compat":
        base_url = raw_base_url or DEFAULT_OPENAI_COMPAT_BASE_URL
        raw_api_key = os.environ.get("CLEA_PLANNER_API_KEY", "").strip()
        api_key = raw_api_key or ("ollama" if is_localhost_url(base_url) else None)
        resolved_model = explicit_model or env_model or DEFAULT_OPENAI_COMPAT_MODEL
        reasoning_effort = os.environ.get("CLEA_PLANNER_REASONING_EFFORT", "").strip().lower()
        timeout_s = _parse_optional_float("CLEA_PLANNER_TIMEOUT_S")
        temperature = _parse_optional_float("CLEA_PLANNER_TEMPERATURE")
        if (
            temperature is None
            and is_localhost_url(base_url)
            and (not reasoning_effort or reasoning_effort == "none")
        ):
            # Local non-thinking models (e.g. Ollama qwen3.5:4b with default temp=1.0)
            # produce far more reliable grounded tool calls at low temperature.
            temperature = 0.1
        return PlannerBackendConfig(
            provider="openai_compat",
            model=resolved_model,
            base_url=base_url,
            api_key=api_key,
            reasoning_effort=reasoning_effort or None,
            timeout_s=max(1.0, timeout_s)
            if timeout_s is not None
            else DEFAULT_OPENAI_COMPAT_TIMEOUT_S,
            temperature=temperature,
        )

    resolved_model = explicit_model or env_model or DEFAULT_GEMINI_MODEL
    return PlannerBackendConfig(
        provider="gemini",
        model=resolved_model,
    )


def build_planner_provider(*, model: str | None = None) -> LLMProvider:
    """Instantiate the configured ``LLMProvider`` for ``TaskPlanner``."""
    cfg = load_planner_config(model=model)
    if cfg.provider == "openai_compat":
        return OpenAICompatProvider(
            base_url=cfg.base_url or DEFAULT_OPENAI_COMPAT_BASE_URL,
            model=cfg.model,
            api_key=cfg.api_key,
            reasoning_effort=cfg.reasoning_effort,
            timeout_s=cfg.timeout_s,
            temperature=cfg.temperature,
        )
    return GeminiProvider(model=cfg.model)


def load_consolidation_config() -> ConsolidationBackendConfig:
    """Load optional background memory consolidation provider settings from env."""
    use_planner = _env_truthy("CLEA_CONSOLIDATION_USE_PLANNER")
    raw_provider = os.environ.get("CLEA_CONSOLIDATION_PROVIDER", "").strip()
    raw_base_url = os.environ.get("CLEA_CONSOLIDATION_BASE_URL", "").strip()
    raw_model = os.environ.get("CLEA_CONSOLIDATION_MODEL", "").strip() or None
    raw_api_key = os.environ.get("CLEA_CONSOLIDATION_API_KEY", "").strip() or None
    raw_effort = os.environ.get("CLEA_CONSOLIDATION_REASONING_EFFORT", "").strip().lower() or None

    provider: ConsolidationProviderKind = "default"
    if raw_provider:
        provider = _normalize_provider_kind(raw_provider, env_name="CLEA_CONSOLIDATION_PROVIDER")
    elif raw_base_url:
        provider = "openai_compat"

    explicit_timeout = _parse_optional_float("CLEA_CONSOLIDATION_TIMEOUT_S")
    if explicit_timeout is None:
        explicit_timeout = _parse_optional_float("CLEA_CONSOLIDATION_TIMEOUT_SECONDS")
    planner_timeout = _parse_optional_float("CLEA_PLANNER_TIMEOUT_S")
    timeout_s = (
        explicit_timeout
        if explicit_timeout is not None
        else (planner_timeout if planner_timeout is not None else DEFAULT_OPENAI_COMPAT_TIMEOUT_S)
    )
    temperature = _parse_optional_float("CLEA_CONSOLIDATION_TEMPERATURE")

    return ConsolidationBackendConfig(
        use_planner=use_planner,
        provider=provider,
        model=raw_model,
        base_url=raw_base_url or None,
        api_key=raw_api_key,
        reasoning_effort=raw_effort,
        timeout_s=max(1.0, timeout_s),
        explicit_timeout_s=max(1.0, explicit_timeout) if explicit_timeout is not None else None,
        temperature=temperature,
    )


def has_consolidation_provider_override() -> bool:
    """Return True when env explicitly routes consolidation away from the default provider."""
    cfg = load_consolidation_config()
    return cfg.use_planner or cfg.provider != "default" or cfg.model is not None


def resolve_consolidation_provider(
    *,
    default_provider: LLMProvider,
    planner_provider: LLMProvider | None = None,
) -> LLMProvider:
    """Resolve the LLMProvider used for background memory consolidation.

    Precedence:
    1. Explicit ``CLEA_CONSOLIDATION_PROVIDER`` (or ``CLEA_CONSOLIDATION_BASE_URL``).
    2. ``CLEA_CONSOLIDATION_USE_PLANNER=1`` (reuses ``planner_provider`` when supplied
       or instantiates the configured planner provider).
    3. ``CLEA_CONSOLIDATION_MODEL`` override on the default provider type.
    4. Fallback to ``default_provider`` (existing behavior preserved verbatim).
    """
    cfg = load_consolidation_config()

    if cfg.provider == "openai_compat":
        planner_cfg = load_planner_config()
        planner_base_url = (
            planner_provider.base_url
            if isinstance(planner_provider, OpenAICompatProvider)
            else (planner_cfg.base_url if planner_cfg.provider == "openai_compat" else None)
        )
        base_url = (cfg.base_url or planner_base_url or DEFAULT_OPENAI_COMPAT_BASE_URL).rstrip("/")
        # Only inherit planner credentials/settings when targeting the same endpoint host/URL
        # so cloud API keys are never leaked to a different consolidation base URL.
        same_planner_endpoint = planner_base_url is not None and (
            base_url == planner_base_url.rstrip("/")
        )
        model = (
            cfg.model
            or (
                planner_provider.model
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else None
            )
            or (
                planner_cfg.model
                if same_planner_endpoint and planner_cfg.provider == "openai_compat"
                else None
            )
            or DEFAULT_OPENAI_COMPAT_MODEL
        )
        api_key = (
            cfg.api_key
            or (
                planner_provider.api_key
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else None
            )
            or (os.environ.get("CLEA_PLANNER_API_KEY", "").strip() if same_planner_endpoint else "")
            or ("ollama" if is_localhost_url(base_url) else None)
        )
        effort = (
            cfg.reasoning_effort
            or (
                planner_provider.reasoning_effort
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else None
            )
            or (planner_cfg.reasoning_effort if same_planner_endpoint else None)
        )
        temperature = cfg.temperature
        if (
            temperature is None
            and same_planner_endpoint
            and isinstance(planner_provider, OpenAICompatProvider)
        ):
            temperature = planner_provider.temperature
        if temperature is None and is_localhost_url(base_url) and (not effort or effort == "none"):
            temperature = 0.1
        effective_key = (api_key or "").strip()
        effective_timeout = (
            cfg.explicit_timeout_s
            if cfg.explicit_timeout_s is not None
            else (
                planner_provider.timeout_s
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else cfg.timeout_s
            )
        )
        if (
            same_planner_endpoint
            and isinstance(planner_provider, OpenAICompatProvider)
            and planner_provider.model == model
            and planner_provider.api_key == effective_key
            and planner_provider.reasoning_effort == effort
            and planner_provider.temperature == temperature
            and planner_provider.timeout_s == effective_timeout
        ):
            return planner_provider
        return OpenAICompatProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            reasoning_effort=effort,
            timeout_s=effective_timeout,
            temperature=temperature,
            transport=(
                planner_provider._transport
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else None
            ),
            client=(
                planner_provider._injected_client
                if same_planner_endpoint and isinstance(planner_provider, OpenAICompatProvider)
                else None
            ),
        )

    if cfg.provider == "gemini":
        if cfg.model is None and isinstance(default_provider, GeminiProvider):
            return default_provider
        target_model = cfg.model or os.environ.get("CLEA_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
        if isinstance(default_provider, GeminiProvider) and default_provider.model == target_model:
            return default_provider
        return GeminiProvider(model=target_model)

    if cfg.use_planner:
        resolved_planner = planner_provider or build_planner_provider()
        if isinstance(resolved_planner, OpenAICompatProvider):
            target_base_url = (cfg.base_url or resolved_planner.base_url).rstrip("/")
            same_endpoint = target_base_url == resolved_planner.base_url.rstrip("/")
            target_model = cfg.model or resolved_planner.model
            target_api_key = (
                cfg.api_key
                if cfg.api_key is not None
                else (
                    resolved_planner.api_key
                    if same_endpoint
                    else ("ollama" if is_localhost_url(target_base_url) else None)
                )
            )
            effective_key = (target_api_key or "").strip()
            target_effort = (
                cfg.reasoning_effort
                if cfg.reasoning_effort is not None
                else resolved_planner.reasoning_effort
            )
            target_temp = (
                cfg.temperature if cfg.temperature is not None else resolved_planner.temperature
            )
            target_timeout = (
                cfg.explicit_timeout_s
                if cfg.explicit_timeout_s is not None
                else resolved_planner.timeout_s
            )
            if (
                same_endpoint
                and resolved_planner.model == target_model
                and resolved_planner.api_key == effective_key
                and resolved_planner.reasoning_effort == target_effort
                and resolved_planner.temperature == target_temp
                and resolved_planner.timeout_s == target_timeout
            ):
                return resolved_planner
            return OpenAICompatProvider(
                base_url=target_base_url,
                model=target_model,
                api_key=target_api_key,
                reasoning_effort=target_effort,
                timeout_s=target_timeout,
                temperature=target_temp,
                compact_tool_schemas=(
                    resolved_planner.compact_tool_schemas if same_endpoint else None
                ),
                transport=resolved_planner._transport if same_endpoint else None,
                client=resolved_planner._injected_client if same_endpoint else None,
            )
        if cfg.model is None or resolved_planner.model_name == cfg.model:
            return resolved_planner
        return GeminiProvider(model=cfg.model)

    if cfg.model is not None:
        if isinstance(default_provider, OpenAICompatProvider):
            target_effort = (
                cfg.reasoning_effort
                if cfg.reasoning_effort is not None
                else default_provider.reasoning_effort
            )
            target_temp = (
                cfg.temperature if cfg.temperature is not None else default_provider.temperature
            )
            target_timeout = (
                cfg.explicit_timeout_s
                if cfg.explicit_timeout_s is not None
                else default_provider.timeout_s
            )
            if (
                default_provider.model == cfg.model
                and default_provider.reasoning_effort == target_effort
                and default_provider.temperature == target_temp
                and default_provider.timeout_s == target_timeout
            ):
                return default_provider
            return OpenAICompatProvider(
                base_url=default_provider.base_url,
                model=cfg.model,
                api_key=default_provider.api_key,
                reasoning_effort=target_effort,
                timeout_s=target_timeout,
                temperature=target_temp,
                compact_tool_schemas=default_provider.compact_tool_schemas,
                transport=default_provider._transport,
                client=default_provider._injected_client,
            )
        if isinstance(default_provider, GeminiProvider):
            if default_provider.model == cfg.model:
                return default_provider
            return GeminiProvider(model=cfg.model)

    if (
        load_routing_config().routing_mode == "local_only"
        and planner_provider is not None
        and isinstance(planner_provider, OpenAICompatProvider)
        and is_localhost_url(planner_provider.base_url)
    ):
        return planner_provider

    return default_provider
