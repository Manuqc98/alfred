"""Módulo de procesamiento de voz de Alfred (exportación perezosa PEP 562)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from alfred.voice.transcriber import WhisperTranscriber

__all__ = ["WhisperTranscriber"]

_EXPORTS = {
    "WhisperTranscriber": ("alfred.voice.transcriber", "WhisperTranscriber"),
}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        value = getattr(import_module(module_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
