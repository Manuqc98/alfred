"""Tests para el módulo de configuración."""

from pathlib import Path

from alfred.config import Settings


def test_settings_valid(monkeypatch):
    """Verifica la carga correcta de configuración con datos válidos."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "987654321")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings(_env_file=None)
    assert (
        settings.telegram_bot_token.get_secret_value()
        == "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    )
    assert settings.telegram_allowed_user_id == 987654321
    assert settings.log_level == "DEBUG"
    assert settings.vault_path == Path.home() / "SegundoCerebro"
    assert settings.voice_transcriber == "whisper"
    assert settings.whisper_model == "small"
    assert settings.alfred_tone == "jarvis"
