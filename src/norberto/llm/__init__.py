"""Capa de abstracción LLM agnóstica de Norberto."""

from norberto.llm.base import LLMProvider
from norberto.llm.factory import get_llm_provider
from norberto.llm.gemini import GeminiProvider
from norberto.llm.types import (
    GenerateOptions,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)

__all__ = [
    "LLMProvider",
    "GeminiProvider",
    "get_llm_provider",
    "Role",
    "Message",
    "ToolCall",
    "ToolResult",
    "ToolSpec",
    "Usage",
    "GenerateOptions",
    "LLMResponse",
]
