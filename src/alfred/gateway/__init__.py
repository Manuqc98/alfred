"""Módulo de Gateway de Telegram de Alfred (exportación perezosa PEP 562)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from alfred.gateway.bot import create_bot_application

__all__ = ["create_bot_application"]

_EXPORTS = {
    "create_bot_application": ("alfred.gateway.bot", "create_bot_application"),
}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        value = getattr(import_module(module_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
