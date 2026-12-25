"""Unit tests for voice CLI commands (voice, voice doctor, voice test)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from clea.surfaces.cli.main import build_parser, main
from clea.surfaces.cli.voice import (
    _check_live_api_connection,
    run_voice_doctor,
    run_voice_service,
    run_voice_test,
)
from clea.surfaces.voice.audio import AudioDeviceNotFoundError
from clea.surfaces.voice.lock import VoiceAlreadyRunningError
from clea.surfaces.voice.wake_word import WakeWordModelNotFoundError


def test_voice_cli_parser_subcommands() -> None:
    parser = build_parser()
    args_doctor = parser.parse_args(["voice", "doctor"])
    assert args_doctor.command == "voice"
    assert args_doctor.voice_subcommand == "doctor"
    assert args_doctor.download_models is False

    args_doctor_dl = parser.parse_args(["voice", "doctor", "--download-models"])
    assert args_doctor_dl.download_models is True

    args_test = parser.parse_args(["voice", "test"])
    assert args_test.command == "voice"
    assert args_test.voice_subcommand == "test"

    args_default = parser.parse_args(["voice"])
    assert args_default.command == "voice"
    assert args_default.voice_subcommand is None
    assert args_default.debug_audio is False

    args_voice_debug = parser.parse_args(["voice", "--debug-audio"])
    assert args_voice_debug.command == "voice"
    assert args_voice_debug.debug_audio is True

    args_test_debug = parser.parse_args(["voice", "test", "--debug-audio"])
    assert args_test_debug.voice_subcommand == "test"
    assert args_test_debug.debug_audio is True


def test_voice_doctor_does_not_download_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))

    # Run doctor without --download-models (mock host audio to keep tests offline/deterministic)
    with (
        patch("clea.surfaces.cli.voice.list_audio_devices", return_value=[]),
        patch("clea.surfaces.cli.voice.resolve_audio_device", side_effect=RuntimeError("mocked")),
    ):
        run_voice_doctor(download_models=False)
    captured = capsys.readouterr().out

    assert "Clea Voice Doctor" in captured
    assert "Missing" in captured
    assert "clea voice doctor --download-models" in captured
    assert "never downloads models silently" in captured

    # Verify no model files were downloaded
    models_dir = tmp_path / "models"
    assert not (models_dir / "hey_jarvis_v0.1.onnx").exists()


def test_voice_doctor_with_download_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))

    with (
        patch("clea.surfaces.cli.voice.list_audio_devices", return_value=[]),
        patch("clea.surfaces.cli.voice.resolve_audio_device", side_effect=RuntimeError("mocked")),
        patch("clea.surfaces.cli.voice.download_wake_word_models") as mock_dl,
    ):
        run_voice_doctor(download_models=True)
        assert mock_dl.called

    captured = capsys.readouterr().out
    assert "Downloading missing models" in captured


def test_voice_test_runs_cleanly(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    with (
        patch("clea.surfaces.cli.voice.AudioManager") as mock_audio_cls,
        patch(
            "clea.surfaces.cli.voice._run_live_voice_test_prompt",
            new_callable=AsyncMock,
        ) as mock_live,
    ):
        mock_audio = MagicMock()
        mock_audio_cls.return_value = mock_audio
        run_voice_test()

    captured = capsys.readouterr().out
    assert "Clea Voice Test" in captured
    assert "Testing audio output" in captured
    assert mock_live.called


def test_voice_service_catches_already_running(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("clea.surfaces.cli.voice.VoiceRunner") as mock_runner_cls:
        mock_runner = MagicMock()
        mock_runner.run_forever.side_effect = VoiceAlreadyRunningError("already running")
        mock_runner_cls.return_value = mock_runner

        with pytest.raises(SystemExit) as exc:
            run_voice_service()
        assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "already running" in err


def test_voice_service_catches_missing_models(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("clea.surfaces.cli.voice.VoiceRunner") as mock_runner_cls:
        mock_runner_cls.side_effect = WakeWordModelNotFoundError("missing models")

        with pytest.raises(SystemExit) as exc:
            run_voice_service()
        assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "missing models" in err


def test_main_dispatches_voice_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("clea.surfaces.cli.main.load_dotenv", lambda: None)
    with patch("clea.surfaces.cli.voice.run_voice_doctor") as mock_doc:
        main(["voice", "doctor", "--download-models"])
        assert mock_doc.called
        assert mock_doc.call_args.kwargs == {"download_models": True}

    with patch("clea.surfaces.cli.voice.run_voice_test") as mock_test:
        main(["voice", "test"])
        assert mock_test.called

    with patch("clea.surfaces.cli.voice.run_voice_service") as mock_srv:
        main(["voice"])
        assert mock_srv.called


def test_voice_doctor_diagnostics_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key")
    (tmp_path / "session_token").write_text("test-session-token", encoding="utf-8")
    fake_device = {
        "index": 1,
        "name": "Microphone Array",
        "hostapi_name": "Windows WASAPI",
        "max_input_channels": 2,
        "max_output_channels": 2,
        "default_samplerate": 48000,
    }
    with (
        patch("clea.surfaces.cli.voice.list_audio_devices", return_value=[fake_device]),
        patch("clea.surfaces.cli.voice.resolve_audio_device", return_value=fake_device),
        patch("clea.surfaces.cli.voice._run_mic_check", return_value=(150.0, 500.0)),
        patch(
            "clea.surfaces.cli.voice._check_daemon_ping",
            return_value=(True, "Daemon answered health.ping over ws://127.0.0.1:8765 (healthy)."),
        ),
        patch(
            "clea.surfaces.cli.voice._check_live_api_connection",
            return_value=(True, "Connected successfully to Gemini Live API."),
        ),
    ):
        run_voice_doctor()

    out = capsys.readouterr().out
    assert "Selected input device: #1 'Microphone Array'" in out
    assert "3-second mic check: RMS = 150.0, Peak = 500.0" in out
    assert "Daemon answered health.ping" in out
    assert "Connected successfully to Gemini Live API" in out


def test_voice_service_does_not_pin_stale_token_and_handles_audio_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))
    token_file = tmp_path / "session_token"
    token_file.write_text("stale-token", encoding="utf-8")

    with patch("clea.surfaces.cli.voice.VoiceRunner") as mock_runner_cls:
        mock_runner = MagicMock()
        mock_runner.run_forever.side_effect = AudioDeviceNotFoundError("No mic found")
        mock_runner_cls.return_value = mock_runner

        with pytest.raises(SystemExit) as exc:
            run_voice_service()
        assert exc.value.code == 1

    assert mock_runner_cls.call_args.kwargs["token"] is None
    err = capsys.readouterr().err
    assert "No mic found" in err


def test_voice_service_headless_pythonw_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging
    import sys

    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        with patch("clea.surfaces.cli.voice.VoiceRunner") as mock_runner_cls:
            mock_runner = MagicMock()
            mock_runner.run_forever.side_effect = VoiceAlreadyRunningError("already running")
            mock_runner_cls.return_value = mock_runner

            with pytest.raises(SystemExit) as exc:
                run_voice_service()
            assert exc.value.code == 1

        log_file = tmp_path / "logs" / "voice.log"
        assert log_file.is_file()
        assert "already running" in log_file.read_text(encoding="utf-8")
    finally:
        for h in root.handlers:
            h.close()
        root.handlers = old_handlers


def test_voice_service_catches_portaudio_error_in_headless_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging
    import sys

    import sounddevice as sd

    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        with patch("clea.surfaces.cli.voice.VoiceRunner") as mock_runner_cls:
            mock_runner = MagicMock()
            mock_runner.run_forever.side_effect = sd.PortAudioError("WASAPI unavailable")
            mock_runner_cls.return_value = mock_runner

            with pytest.raises(SystemExit) as exc:
                run_voice_service()
            assert exc.value.code == 1

        log_file = tmp_path / "logs" / "voice.log"
        assert log_file.is_file()
        log_text = log_file.read_text(encoding="utf-8")
        assert "Clea daemon session token not found yet" in log_text
        assert "WASAPI unavailable" in log_text
    finally:
        for h in root.handlers:
            h.close()
        root.handlers = old_handlers


async def test_check_live_api_connection_reports_active_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLEA_LIVE_MODEL", raising=False)
    fake_backend = MagicMock()
    fake_backend.model_name = "gemini-4-live"
    fake_backend.connect = AsyncMock()
    fake_backend.close = AsyncMock()

    with patch(
        "clea.surfaces.voice.backends.gemini_live.GeminiLiveBackend",
        return_value=fake_backend,
    ):
        ok, msg = await _check_live_api_connection("fake-key")

    assert ok is True
    assert msg == "Connected successfully to Gemini Live API (gemini-4-live)."
    fake_backend.connect.assert_awaited_once()
    fake_backend.close.assert_awaited_once()


def test_run_voice_diagnose_mic_handles_mic_privacy_denied_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_voice_diagnose_mic returns ok=False cleanly when OS mic privacy is denied."""
    from clea.surfaces.cli.voice import run_voice_diagnose_mic

    monkeypatch.setattr(
        "clea.surfaces.voice.audio.is_microphone_access_allowed",
        lambda: (False, "windows_system_microphone_denied"),
    )
    monkeypatch.setattr(
        "clea.surfaces.cli.voice.list_candidate_audio_devices",
        lambda *_a, **_kw: [
            {
                "index": 14,
                "name": "Microphone Array (Realtek(R) Audio)",
                "hostapi_name": "Windows WASAPI",
                "default_samplerate": 48000.0,
                "max_input_channels": 2,
            }
        ],
    )
    output_lines: list[str] = []
    result = run_voice_diagnose_mic(
        duration=0.2,
        print_fn=output_lines.append,
        detector_factory=lambda **_kw: MagicMock(
            active_engine="livekit",
            model_path="test.onnx",
            threshold=0.5,
        ),
    )
    assert result["ok"] is False
    assert "windows_system_microphone_denied" in result["error"]
    assert any("microphone access is denied" in line.lower() for line in output_lines)
