"""Módulo de transcripción de notas de voz (Faster-Whisper local y Gemini multimodal)."""

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from alfred.config import Settings

logger = logging.getLogger("alfred.voice.transcriber")

DEFAULT_INITIAL_PROMPT: str = (
    "Alfred, Obsidian, vault, Segundo Cerebro, Markdown, GTD, Hevy, gimnasio, "
    "entrenamiento, finanzas, inversiones, Telegram, Google Calendar, Python, Linux."
)


class WhisperTranscriber:
    """Transcriptor de audio local optimizado con Faster-Whisper y carga perezosa."""

    def __init__(
        self,
        model_name: str = "small",
        device: str = "auto",
        compute_type: str = "int8",
        initial_prompt: Optional[str] = DEFAULT_INITIAL_PROMPT,
        idle_unload_seconds: float = 300.0,
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.initial_prompt = initial_prompt
        self.idle_unload_seconds = max(0.0, float(idle_unload_seconds))
        self._model = None
        self._lock = asyncio.Lock()
        self._idle_task: Optional[asyncio.Task[None]] = None
        self._generation: int = 0

    def _init_model(self, force_cpu: bool = False):
        """Carga el modelo en memoria con fallback inteligente de GPU a CPU."""
        if self._model is not None and not force_cpu:
            return self._model

        import numpy as np
        from faster_whisper import WhisperModel

        target_device = "cpu" if force_cpu else self.device
        if target_device in ("auto", "cuda"):
            try:
                logger.info(
                    "Intentando inicializar Faster-Whisper en GPU (CUDA) con modelo '%s'...",
                    self.model_name,
                )
                cuda_model = WhisperModel(
                    self.model_name,
                    device="cuda",
                    compute_type=self.compute_type,
                )
                # Verificación activa: comprobar enlace dinámico con libcublas/cuDNN
                dummy = np.zeros(1600, dtype=np.float32)
                list(cuda_model.transcribe(dummy)[0])
                self._model = cuda_model
                logger.info("Faster-Whisper verificado y cargado exitosamente en GPU (CUDA).")
                return self._model
            except Exception as e:
                logger.warning(
                    "No fue posible ejecutar Faster-Whisper en GPU (%s). Fallback automático a CPU.",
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
            compute_type="int8",
        )
        logger.info("Faster-Whisper cargado exitosamente en CPU.")
        return self._model

    def _cancel_idle_unload(self) -> None:
        """Cancela el temporizador de descarga automática si hay uno pendiente."""
        task = self._idle_task
        self._idle_task = None
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def _schedule_idle_unload(self, generation: int) -> None:
        """Programa la descarga del modelo tras un periodo sin transcripciones."""
        if self.idle_unload_seconds <= 0 or self._model is None:
            return
        self._cancel_idle_unload()

        async def _wait_and_unload() -> None:
            try:
                await asyncio.sleep(self.idle_unload_seconds)
            except asyncio.CancelledError:
                return
            async with self._lock:
                if self._generation == generation and self._model is not None:
                    logger.info(
                        "Whisper inactivo tras %.0fs; descargando modelo para liberar RAM.",
                        self.idle_unload_seconds,
                    )
                    self.unload_model()

        self._idle_task = asyncio.create_task(_wait_and_unload(), name="whisper-idle-unload")

    def unload_model(self) -> None:
        """Libera el modelo de Faster-Whisper de la memoria RAM y VRAM."""
        import gc

        self._cancel_idle_unload()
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
        """Función síncrona interna ejecutada en hilo dedicado con fallback garantizado a CPU."""
        model = self._init_model()
        try:
            segments, info = model.transcribe(
                audio_path,
                language=language,
                beam_size=5,
                vad_filter=True,
                initial_prompt=self.initial_prompt,
            )
            transcribed_text = " ".join(seg.text for seg in segments).strip()
            logger.info(
                "Audio transcrito exitosamente (%s, prob=%.2f, %d caracteres).",
                info.language,
                info.language_probability,
                len(transcribed_text),
            )
            return transcribed_text
        except Exception as e:
            logger.warning(
                "Error en transcripción con modelo activo (%s). Reintentando en CPU de respaldo...",
                e,
            )
            fallback_model = self._init_model(force_cpu=True)
            segments, info = fallback_model.transcribe(
                audio_path,
                language=language,
                beam_size=5,
                vad_filter=True,
                initial_prompt=self.initial_prompt,
            )
            transcribed_text = " ".join(seg.text for seg in segments).strip()
            logger.info(
                "Audio transcrito en CPU de respaldo (%s, prob=%.2f, %d caracteres).",
                info.language,
                info.language_probability,
                len(transcribed_text),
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
            self._cancel_idle_unload()
            self._generation += 1
            generation = self._generation
            try:
                return await asyncio.to_thread(self._sync_transcribe, path_str, language)
            finally:
                self._schedule_idle_unload(generation)


class GeminiTranscriber:
    """Transcriptor multimodal basado en la API oficial de Google Gemini (usa LLM_MODEL)."""

    def __init__(self, api_key: str, model_name: str = "gemini-3.5-flash-lite") -> None:
        self.api_key = api_key
        self.model_name = model_name
        self._client: Optional[object] = None

    def _get_client(self):
        if self._client is None:
            from google import genai
            from google.genai import types

            self._client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(timeout=60_000),
            )
        return self._client

    def unload_model(self) -> None:
        """Compatibilidad con interfaz de reposo profundo (no retiene pesos en memoria local)."""
        pass

    async def transcribe(
        self,
        audio_path: Path | str,
        language: str = "es",
    ) -> str:
        """Transcribe un archivo de audio enviándolo de forma segura y directa a Gemini."""
        path = Path(audio_path)
        if not path.exists():
            return ""

        from google.genai import types

        client = self._get_client()
        suffix = path.suffix.lower()
        if suffix in (".oga", ".ogg", ".opus"):
            mime_type = "audio/ogg"
        elif suffix == ".mp3":
            mime_type = "audio/mp3"
        else:
            mime_type = "audio/wav"

        audio_bytes = await asyncio.to_thread(path.read_bytes)
        part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)

        prompt = (
            "Transcribe el siguiente archivo de audio exactamente palabra por palabra en español. "
            "Devuelve única y exclusivamente el texto transcrito de forma literal. "
            "No incluyas comillas, ni preámbulos, ni etiquetas, ni notas explicativas. "
            "Si el audio no contiene voz humana audible o está vacío, no devuelvas nada."
        )

        response = await asyncio.to_thread(
            client.models.generate_content,
            model=self.model_name,
            contents=[part, prompt],
        )

        text = response.text.strip() if response.text else ""
        logger.info(
            "Audio transcrito con Gemini (%s caracteres, audio %d bytes).",
            len(text),
            len(audio_bytes),
        )
        return text


def create_transcriber(
    settings: "Settings",
) -> WhisperTranscriber | GeminiTranscriber:
    """Factoría para instanciar el transcriptor configurado ('whisper' o 'gemini')."""
    provider = getattr(settings, "voice_transcriber", "whisper").lower()
    if provider == "gemini":
        api_key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else ""
        logger.info("Inicializando GeminiTranscriber con modelo %s...", settings.llm_model)
        return GeminiTranscriber(api_key=api_key, model_name=settings.llm_model)

    logger.info(
        "Inicializando WhisperTranscriber local (modelo '%s', device='%s')...",
        settings.whisper_model,
        settings.whisper_device,
    )
    initial_prompt = getattr(settings, "whisper_initial_prompt", None) or DEFAULT_INITIAL_PROMPT
    idle_unload = getattr(settings, "whisper_idle_unload_seconds", 300)
    return WhisperTranscriber(
        model_name=settings.whisper_model,
        device=settings.whisper_device,
        compute_type=settings.whisper_compute_type,
        initial_prompt=initial_prompt,
        idle_unload_seconds=idle_unload,
    )
