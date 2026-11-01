"""Tests para el transcriptor de voz WhisperTranscriber."""

from unittest.mock import MagicMock, patch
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
    )
