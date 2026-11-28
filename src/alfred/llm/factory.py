"""Factoría y registro para instanciar proveedores de LLM según la configuración."""

import logging
from typing import Optional, Sequence

from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.gemini import GeminiProvider

logger = logging.getLogger("alfred.llm.factory")


def get_llm_provider(
    settings: Settings,
    model_name: Optional[str] = None,
    fallback_chain: Optional[Sequence[str]] = None,
    timeout_ms: int = GeminiProvider.DEFAULT_TIMEOUT_MS,
) -> LLMProvider:
    """Devuelve la instancia del proveedor LLM configurado en Settings.

    `model_name` permite instanciar el mismo proveedor con otro modelo (p. ej. el ligero) y
    `fallback_chain`, sustituir su cadena de respaldo.
    """
    provider_key = settings.llm_provider.strip().lower()
    model = model_name or settings.llm_model

    if provider_key == "gemini":
        if not settings.gemini_api_key:
            raise ValueError("El proveedor 'gemini' requiere GEMINI_API_KEY configurada en .env.")
        logger.info("Inicializando GeminiProvider con modelo: %s", model)
        return GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model_name=model,
            fallback_model=settings.llm_fallback_model,
            fallback_chain=fallback_chain,
            timeout_ms=timeout_ms,
        )

    raise ValueError(
        f"Proveedor LLM '{provider_key}' no soportado. Opciones disponibles: 'gemini'."
    )


def get_light_llm_provider(settings: Settings) -> Optional[LLMProvider]:
    """Devuelve el proveedor del modelo ligero para tareas de fondo, si está configurado."""
    if not settings.llm_light_model:
        return None
    return get_llm_provider(settings, model_name=settings.llm_light_model)
