"""Tipos de datos neutros e independientes del proveedor para la capa LLM de Alfred."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


class Role(str, Enum):
    """Roles de mensaje estandarizados en Alfred."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


@dataclass
class ToolCall:
    """Representación neutra de una invocación de herramienta solicitada por el LLM."""

    id: str
    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    thought_signature: Optional[str] = None


@dataclass
class ToolResult:
    """Resultado devuelto tras ejecutar una herramienta."""

    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass
class ToolSpec:
    """Especificación neutra de una herramienta basada en JSON Schema estándar."""

    name: str
    description: str
    parameters: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Attachment:
    """Adjunto binario (p. ej. imagen) enviado al LLM solo en el turno actual; no se persiste."""

    mime_type: str
    data: bytes


@dataclass
class Message:
    """Mensaje estructurado neutro en la conversación."""

    role: Role
    content: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None
    tool_results: Optional[List[ToolResult]] = None
    provider_meta: Optional[Dict[str, Any]] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    attachments: Optional[List[Attachment]] = None

    @classmethod
    def user(cls, text: str, attachments: Optional[List[Attachment]] = None) -> "Message":
        return cls(role=Role.USER, content=text, attachments=attachments)

    @classmethod
    def assistant(
        cls,
        text: Optional[str] = None,
        tool_calls: Optional[List[ToolCall]] = None,
        provider_meta: Optional[Dict[str, Any]] = None,
    ) -> "Message":
        return cls(
            role=Role.ASSISTANT,
            content=text,
            tool_calls=tool_calls,
            provider_meta=provider_meta,
        )

    @classmethod
    def system(cls, text: str) -> "Message":
        return cls(role=Role.SYSTEM, content=text)

    @classmethod
    def tool(cls, results: List[ToolResult]) -> "Message":
        return cls(role=Role.TOOL, tool_results=results)


@dataclass
class Usage:
    """Métricas normalizadas de consumo de tokens."""

    prompt_tokens: int = 0  # Incluye los servidos desde caché
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    thoughts_tokens: int = 0  # Razonamiento interno: se factura como salida


@dataclass
class GenerateOptions:
    """Opciones de generación de respuestas del LLM."""

    temperature: float = 0.7
    max_tokens: Optional[int] = None
    system_instruction: Optional[str] = None
    thinking_level: Optional[str] = None
    # "application/json" pide al modelo una respuesta que sea solo JSON
    response_mime_type: Optional[str] = None
    # Si coincide con algún modelo configurado, se intenta primero (ej. mantener caché tras fallback)
    preferred_model: Optional[str] = None


@dataclass
class LLMResponse:
    """Respuesta estandarizada emitida por cualquier proveedor LLM."""

    content: Optional[str] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    provider_meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)
