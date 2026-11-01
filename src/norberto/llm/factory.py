"""Factoría y registro para instanciar proveedores de LLM según la configuración."""

import logging
from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.gemini import GeminiProvider

logger = logging.getLogger("norberto.llm.factory")


def get_llm_provider(settings: Settings) -> LLMProvider:
    """Devuelve la instancia del proveedor LLM configurado en Settings."""
    provider_key = settings.llm_provider.strip().lower()

    if provider_key == "gemini":
        if not settings.gemini_api_key:
            raise ValueError(
                "El proveedor 'gemini' requiere GEMINI_API_KEY configurada en .env."
            )
        logger.info(
            "Inicializando GeminiProvider con modelo: %s",
            settings.llm_model,
        )
        return GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model_name=settings.llm_model,
        )

    raise ValueError(
        f"Proveedor LLM '{provider_key}' no soportado. Opciones disponibles: 'gemini'."
    )
