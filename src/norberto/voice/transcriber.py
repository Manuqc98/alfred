"""Módulo de transcripción local de notas de voz utilizando Faster-Whisper."""

import asyncio
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger("norberto.voice.transcriber")


class WhisperTranscriber:
    """Transcriptor de audio local optimizado con Faster-Whisper y carga perezosa."""

    def __init__(
        self,
        model_name: str = "base",
        device: str = "auto",
        compute_type: str = "int8",
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self._model = None
        self._lock = asyncio.Lock()

    def _init_model(self):
        """Carga el modelo en memoria con fallback inteligente de GPU a CPU."""
        if self._model is not None:
            return self._model

        from faster_whisper import WhisperModel

        target_device = self.device
        if target_device == "auto":
            try:
                logger.info(
                    "Intentando inicializar Faster-Whisper en GPU (CUDA) con modelo '%s'...",
                    self.model_name,
                )
                self._model = WhisperModel(
                    self.model_name,
                    device="cuda",
                    compute_type=self.compute_type,
                )
                logger.info("Faster-Whisper cargado exitosamente en GPU (CUDA).")
                return self._model
            except Exception as e:
                logger.warning(
                    "No fue posible inicializar Faster-Whisper en GPU (%s). Pasando a CPU.",
                    e,
                )
                target_device = "cpu"

        logger.info(
            "Cargando Faster-Whisper en CPU (modelo '%s', compute_type='%s')...",
            self.model_name,
            self.compute_type,
        )
        self._model = WhisperModel(
            self.model_name,
            device="cpu",
            compute_type=self.compute_type,
        )
        logger.info("Faster-Whisper cargado exitosamente en CPU.")
        return self._model

    def unload_model(self) -> None:
        """Libera el modelo de Faster-Whisper de la memoria RAM y VRAM."""
        import gc
        if self._model is not None:
            del self._model
            self._model = None
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except ImportError:
                pass
            logger.info("Modelo de Faster-Whisper descargado de la memoria.")

    def _sync_transcribe(self, audio_path: str, language: str = "es") -> str:
        """Función síncrona interna ejecutada en hilo dedicado."""
        model = self._init_model()
        segments, info = model.transcribe(
            audio_path,
            language=language,
            beam_size=5,
            vad_filter=True,
        )
        transcribed_text = " ".join(seg.text for seg in segments).strip()
        logger.info(
            "Audio transcrito (%s, prob=%.2f): '%s'",
            info.language,
            info.language_probability,
            transcribed_text,
        )
        return transcribed_text

    async def transcribe(
        self,
        audio_path: Path | str,
        language: str = "es",
    ) -> str:
        """Transcribe un archivo de audio de forma asíncrona sin bloquear el event loop."""
        path_str = str(audio_path)
        async with self._lock:
            return await asyncio.to_thread(self._sync_transcribe, path_str, language)
