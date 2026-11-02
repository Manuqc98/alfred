"""Capa de abstracción LLM agnóstica de Alfred."""

from alfred.llm.base import LLMProvider
from alfred.llm.factory import get_llm_provider
from alfred.llm.gemini import GeminiProvider
from alfred.llm.types import (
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
