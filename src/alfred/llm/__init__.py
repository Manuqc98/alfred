"""Capa de abstracción LLM agnóstica de Alfred (exportación perezosa PEP 562)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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

_EXPORTS = {
    "LLMProvider": ("alfred.llm.base", "LLMProvider"),
    "GeminiProvider": ("alfred.llm.gemini", "GeminiProvider"),
    "get_llm_provider": ("alfred.llm.factory", "get_llm_provider"),
    "Role": ("alfred.llm.types", "Role"),
    "Message": ("alfred.llm.types", "Message"),
    "ToolCall": ("alfred.llm.types", "ToolCall"),
    "ToolResult": ("alfred.llm.types", "ToolResult"),
    "ToolSpec": ("alfred.llm.types", "ToolSpec"),
    "Usage": ("alfred.llm.types", "Usage"),
    "GenerateOptions": ("alfred.llm.types", "GenerateOptions"),
    "LLMResponse": ("alfred.llm.types", "LLMResponse"),
}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        value = getattr(import_module(module_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
