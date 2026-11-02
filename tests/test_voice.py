"""Tests para el transcriptor de voz WhisperTranscriber."""

from unittest.mock import MagicMock

import pytest

from norberto.voice.transcriber import WhisperTranscriber


@pytest.mark.asyncio
async def test_whisper_transcription_mocked():
    """Verifica que el transcriptor procese el archivo de audio llamando a Faster-Whisper."""
    transcriber = WhisperTranscriber(model_name="base", device="cpu", compute_type="int8")

    mock_segment = MagicMock()
    mock_segment.text = "Hola Norberto, recuerda comprar café"

    mock_info = MagicMock()
    mock_info.language = "es"
    mock_info.language_probability = 0.98

    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], mock_info)

    transcriber._model = mock_model

    text = await transcriber.transcribe("fake_audio.oga", language="es")
    assert text == "Hola Norberto, recuerda comprar café"
    mock_model.transcribe.assert_called_once_with(
        "fake_audio.oga",
        language="es",
        beam_size=5,
        vad_filter=True,
        initial_prompt=transcriber.initial_prompt,
    )


@pytest.mark.asyncio
async def test_gemini_transcription_mocked(tmp_path):
    """Verifica que GeminiTranscriber llame a la API de Gemini con el archivo de audio."""
    from norberto.voice.transcriber import GeminiTranscriber

    audio_file = tmp_path / "test.oga"
    audio_file.write_bytes(b"dummy_oga_bytes")

    transcriber = GeminiTranscriber(api_key="test_key", model_name="gemini-2.5-flash")

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = "Transcripción desde Gemini"
    mock_client.models.generate_content.return_value = mock_response

    transcriber._client = mock_client

    text = await transcriber.transcribe(audio_file)
    assert text == "Transcripción desde Gemini"
    mock_client.models.generate_content.assert_called_once()


def test_create_transcriber_factory():
    """Verifica que create_transcriber devuelva la instancia según settings."""
    from norberto.config import Settings
    from norberto.voice.transcriber import (
        GeminiTranscriber,
        WhisperTranscriber,
        create_transcriber,
    )

    # 1. Por defecto whisper
    s_whisper = Settings(
        telegram_bot_token="test_token",  # type: ignore[call-arg]
        telegram_allowed_user_id=12345,  # type: ignore[call-arg]
        voice_transcriber="whisper",
    )
    t1 = create_transcriber(s_whisper)
    assert isinstance(t1, WhisperTranscriber)

    # 2. Configurado gemini
    s_gemini = Settings(
        telegram_bot_token="test_token",  # type: ignore[call-arg]
        telegram_allowed_user_id=12345,  # type: ignore[call-arg]
        voice_transcriber="gemini",
        gemini_api_key="test_key",  # type: ignore[call-arg]
    )
    t2 = create_transcriber(s_gemini)
    assert isinstance(t2, GeminiTranscriber)
