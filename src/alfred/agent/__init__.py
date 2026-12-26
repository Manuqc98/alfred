"""Módulo del agente orquestador de Alfred (exportación perezosa PEP 562)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from alfred.agent.loop import AgentOrchestrator, ProcessResult
    from alfred.agent.prompt import build_system_prompt

__all__ = ["AgentOrchestrator", "ProcessResult", "build_system_prompt"]

_EXPORTS = {
    "AgentOrchestrator": ("alfred.agent.loop", "AgentOrchestrator"),
    "ProcessResult": ("alfred.agent.loop", "ProcessResult"),
    "build_system_prompt": ("alfred.agent.prompt", "build_system_prompt"),
}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        value = getattr(import_module(module_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
