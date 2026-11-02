"""Tests para el módulo de configuración."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from norberto.config import Settings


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
    assert settings.norberto_tone == "jarvis"


def test_settings_missing_token(monkeypatch):
    """Verifica que falle si falta TELEGRAM_BOT_TOKEN."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "987654321")

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    assert "telegram_bot_token" in str(exc_info.value)


def test_settings_missing_user_id(monkeypatch):
    """Verifica que falle si falta TELEGRAM_ALLOWED_USER_ID."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABC-DEF")
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    assert "telegram_allowed_user_id" in str(exc_info.value)
