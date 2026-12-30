"""Root test configuration and global autouse fixtures for Clea test suite."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

_NO_MODELS_TESTS = {
    "test_check_models_status_empty_dir",
    "test_wake_word_missing_models_raises_clear_error",
    "test_download_wake_word_models_downloads_to_target",
    "test_voice_doctor_does_not_download_silently",
    "test_voice_doctor_with_download_models",
}


@pytest.fixture(autouse=True)
def _sandbox_clea_environment(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Ensure all test executions across the suite are strictly isolated from host Clea data."""
    # Use a dedicated sandbox directory separate from each test's `tmp_path` fixture so
    # pre-seeded logs/models never pollute tests that scan `tmp_path` (e.g. search_files).
    clea_data = tmp_path_factory.mktemp("clea_data")
    (clea_data / "logs").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLEA_DATA_DIR", str(clea_data))
    # Keep unit tests strictly offline and isolated from host wake-word/VAD/model env overrides.
    monkeypatch.setenv("CLEA_WAKEWORD_AUTO_DOWNLOAD", "0")
    monkeypatch.delenv("CLEA_WAKEWORD_MODEL_PATH", raising=False)
    monkeypatch.delenv("CLEA_VAD_SILENCE_DURATION_MS", raising=False)
    monkeypatch.delenv("CLEA_MODEL", raising=False)
    monkeypatch.delenv("CLEA_LIVE_MODEL", raising=False)
    monkeypatch.delenv("CLEA_VISION_GROUND_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_LIVE_API_KEY", raising=False)
    monkeypatch.delenv("CLEA_HOST", raising=False)
    monkeypatch.delenv("CLEA_PORT", raising=False)
    for _planner_var in (
        "CLEA_PLANNER_PROVIDER",
        "CLEA_PLANNER_BASE_URL",
        "CLEA_PLANNER_API_KEY",
        "CLEA_PLANNER_MODEL",
        "CLEA_PLANNER_REASONING_EFFORT",
        "CLEA_PLANNER_TIMEOUT_S",
        "CLEA_PLANNER_TEMPERATURE",
        "CLEA_CONSOLIDATION_USE_PLANNER",
        "CLEA_CONSOLIDATION_PROVIDER",
        "CLEA_CONSOLIDATION_BASE_URL",
        "CLEA_CONSOLIDATION_API_KEY",
        "CLEA_CONSOLIDATION_MODEL",
        "CLEA_CONSOLIDATION_REASONING_EFFORT",
        "CLEA_CONSOLIDATION_TIMEOUT_S",
        "CLEA_CONSOLIDATION_TIMEOUT_SECONDS",
        "CLEA_CONSOLIDATION_TEMPERATURE",
        "CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S",
        "CLEA_FIRST_EVENT_TIMEOUT",
        "CLEA_STREAM_EVENT_TIMEOUT",
        "CLEA_THINKING_LEVEL",
        "CLEA_THINKING_LEVEL_SIMPLE",
        "CLEA_THINKING_LEVEL_CHAT",
        "CLEA_THINKING_LEVEL_COMMANDER",
        "CLEA_THINKING_LEVEL_COMPLEX",
        "CLEA_MAX_OUTPUT_TOKENS",
        "CLEA_AGY_WARM_TTL_S",
    ):
        monkeypatch.delenv(_planner_var, raising=False)
    # Never auto-attach to the user's live Chrome during pytest runs.
    monkeypatch.setenv("CLEA_CDP_DISABLE_AUTO_DISCOVERY", "1")
    monkeypatch.delenv("CLEA_CDP_WS_URL", raising=False)
    monkeypatch.delenv("CLEA_CDP_URL", raising=False)
    # Prevent daemon startup from spawning host Get-StartApps PowerShell, live provider
    # HTTP warmup, or host CLI auto-discovery during unrelated unit tests.
    monkeypatch.setenv("CLEA_DISABLE_STARTUP_APP_WARMUP", "1")
    monkeypatch.setenv("CLEA_DISABLE_STARTUP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("CLEA_DISABLE_HOST_CLI_DISCOVERY", "1")

    from clea.providers.ollama_health import reset_ollama_health_cache
    from clea.tools.cdp_bridge import set_default_cdp_bridge
    from clea.tools.uia_com import set_default_uia_com_engine
    from clea.tools.windows_os import (
        clear_last_screen_geometry,
        invalidate_installed_apps_cache,
    )

    reset_ollama_health_cache()
    set_default_cdp_bridge(None)
    set_default_uia_com_engine(None)
    clear_last_screen_geometry()
    invalidate_installed_apps_cache()

    host_clea = Path(os.environ.get("LOCALAPPDATA", "")) / "clea"
    if host_clea.exists():
        host_models = host_clea / "models"
        if host_models.exists() and request.node.name not in _NO_MODELS_TESTS:
            sandbox_models = clea_data / "models"
            sandbox_models.mkdir(parents=True, exist_ok=True)
            for item in host_models.iterdir():
                if item.is_file():
                    try:
                        # Copy rather than symlink so test writes can NEVER mutate
                        # host %LOCALAPPDATA%\clea.
                        shutil.copy2(item, sandbox_models / item.name)
                    except OSError:
                        pass

    import clea.tools.windows_os as _windows_os

    _orig_get_desktop_name = _windows_os._get_current_desktop_name

    def _default_test_desktop_name(*, user32: object = None, kernel32: object = None) -> str | None:
        if user32 is not None or kernel32 is not None:
            return _orig_get_desktop_name(user32=user32, kernel32=kernel32)
        return "Default"

    monkeypatch.setattr(_windows_os, "_get_current_desktop_name", _default_test_desktop_name)


@pytest.fixture(autouse=True)
def _isolate_host_microphone_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests deterministic even when the host OS denies microphone access.

    Declared as a separate autouse fixture so test modules that define their own
    ``_sandbox_clea_environment`` fixture still inherit microphone privacy isolation.
    """
    import clea.surfaces.voice.audio as _voice_audio

    _orig_is_mic_allowed = _voice_audio.is_microphone_access_allowed

    def _default_test_mic_allowed(*, _read_reg: object = None) -> tuple[bool, str]:
        if _read_reg is not None:
            return _orig_is_mic_allowed(_read_reg=_read_reg)  # type: ignore[arg-type]
        return True, "allowed"

    monkeypatch.setattr(_voice_audio, "is_microphone_access_allowed", _default_test_mic_allowed)
