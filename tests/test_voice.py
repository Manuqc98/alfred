"""Tests para el transcriptor de voz WhisperTranscriber."""

from unittest.mock import MagicMock

import pytest

from alfred.voice.transcriber import WhisperTranscriber


@pytest.mark.asyncio
async def test_whisper_transcription_mocked():
    """Verifica que el transcriptor procese el archivo de audio llamando a Faster-Whisper."""
    transcriber = WhisperTranscriber(model_name="base", device="cpu", compute_type="int8")

    mock_segment = MagicMock()
    mock_segment.text = "Hola Alfred, recuerda comprar café"

    mock_info = MagicMock()
    mock_info.language = "es"
    mock_info.language_probability = 0.98

    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], mock_info)

    transcriber._model = mock_model

    text = await transcriber.transcribe("fake_audio.oga", language="es")
    assert text == "Hola Alfred, recuerda comprar café"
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
    from alfred.voice.transcriber import GeminiTranscriber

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
    from alfred.config import Settings
    from alfred.voice.transcriber import (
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


@pytest.mark.asyncio
async def test_whisper_auto_unloads_after_idle_timeout():
    """El modelo de Whisper se descarga automáticamente de memoria al vencer el tiempo de inactividad."""
    transcriber = WhisperTranscriber(
        model_name="base",
        device="cpu",
        compute_type="int8",
        idle_unload_seconds=0.01,
    )
    mock_segment = MagicMock(text="hola")
    mock_info = MagicMock(language="es", language_probability=0.99)
    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], mock_info)
    transcriber._model = mock_model

    assert await transcriber.transcribe("a.oga") == "hola"
    assert transcriber._model is not None
    assert transcriber._idle_task is not None
    await transcriber._idle_task
    assert transcriber._model is None


@pytest.mark.asyncio
async def test_whisper_idle_timer_resets_on_new_transcription_and_can_be_disabled():
    """Una segunda transcripción reinicia el temporizador; idle_unload_seconds=0 lo desactiva."""
    import asyncio

    # 1. Reinicio del temporizador (comprobación determinista sobre la tarea programada)
    transcriber = WhisperTranscriber(
        model_name="base",
        device="cpu",
        compute_type="int8",
        idle_unload_seconds=0.02,
    )
    mock_segment = MagicMock(text="prueba")
    mock_info = MagicMock(language="es", language_probability=0.99)
    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([mock_segment], mock_info)
    transcriber._model = mock_model

    await transcriber.transcribe("1.oga")
    first_task = transcriber._idle_task
    assert first_task is not None
    assert transcriber._model is not None

    # Segunda transcripción cancela el primer temporizador y crea uno nuevo
    await transcriber.transcribe("2.oga")
    second_task = transcriber._idle_task
    assert second_task is not None and second_task is not first_task
    await asyncio.sleep(0)
    assert first_task.cancelled()
    assert transcriber._model is not None

    await second_task
    assert transcriber._model is None

    # 2. Desactivado con idle_unload_seconds=0
    persistent = WhisperTranscriber(
        model_name="base",
        device="cpu",
        compute_type="int8",
        idle_unload_seconds=0,
    )
    persistent._model = mock_model
    await persistent.transcribe("3.oga")
    assert persistent._model is mock_model
    assert persistent._idle_task is None
