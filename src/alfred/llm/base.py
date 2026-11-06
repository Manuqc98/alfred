"""Interfaz abstracta para adaptadores de modelos de lenguaje en Alfred."""

from abc import ABC, abstractmethod
from typing import List, Optional

from alfred.llm.types import GenerateOptions, LLMResponse, Message, ToolSpec


class LLMProvider(ABC):
    """Contrato base que debe implementar cualquier proveedor de LLM."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Nombre identificativo del proveedor (ej. 'gemini', 'claude')."""
        pass

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Nombre o identificador del modelo en uso (ej. 'gemini-3.5-flash-lite')."""
        pass

    @abstractmethod
    async def generate(
        self,
        messages: List[Message],
        tools: Optional[List[ToolSpec]] = None,
        options: Optional[GenerateOptions] = None,
    ) -> LLMResponse:
        """Genera una respuesta normalizada a partir de un historial y herramientas opcionales."""
        pass
