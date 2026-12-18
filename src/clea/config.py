"""Environment-driven backend configuration for TaskPlanner, consolidation, and Gemini retries."""

from __future__ import annotations

import os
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

DEFAULT_GEMINI_FIRST_EVENT_TIMEOUT_S = 20.0

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_OPENAI_COMPAT_ALIASES = frozenset({"openai_compat", "openai-compat", "openai", "ollama"})


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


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
    temperature: float | None = None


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

    timeout_s = (
        _parse_optional_float("CLEA_CONSOLIDATION_TIMEOUT_S")
        or _parse_optional_float("CLEA_CONSOLIDATION_TIMEOUT_SECONDS")
        or _parse_optional_float("CLEA_PLANNER_TIMEOUT_S")
        or DEFAULT_OPENAI_COMPAT_TIMEOUT_S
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
        if (
            same_planner_endpoint
            and isinstance(planner_provider, OpenAICompatProvider)
            and planner_provider.model == model
            and planner_provider.api_key == effective_key
            and planner_provider.reasoning_effort == effort
            and planner_provider.temperature == temperature
        ):
            return planner_provider
        return OpenAICompatProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            reasoning_effort=effort,
            timeout_s=cfg.timeout_s,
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
        if cfg.model is None or resolved_planner.model_name == cfg.model:
            return resolved_planner
        if isinstance(resolved_planner, OpenAICompatProvider):
            return OpenAICompatProvider(
                base_url=cfg.base_url or resolved_planner.base_url,
                model=cfg.model,
                api_key=cfg.api_key or resolved_planner.api_key,
                reasoning_effort=cfg.reasoning_effort or resolved_planner.reasoning_effort,
                timeout_s=cfg.timeout_s,
                transport=resolved_planner._transport,
                client=resolved_planner._injected_client,
            )
        return GeminiProvider(model=cfg.model)

    if cfg.model is not None:
        if isinstance(default_provider, OpenAICompatProvider):
            if default_provider.model == cfg.model:
                return default_provider
            return OpenAICompatProvider(
                base_url=default_provider.base_url,
                model=cfg.model,
                api_key=default_provider.api_key,
                reasoning_effort=cfg.reasoning_effort or default_provider.reasoning_effort,
                timeout_s=cfg.timeout_s,
                transport=default_provider._transport,
                client=default_provider._injected_client,
            )
        if isinstance(default_provider, GeminiProvider):
            if default_provider.model == cfg.model:
                return default_provider
            return GeminiProvider(model=cfg.model)

    return default_provider
