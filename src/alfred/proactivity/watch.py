"""Contrato común para los vigilantes periódicos de Alfred (ADR-027).

Separa la decisión de cada vigilante (`check(ctx, state, now) -> WatchOutcome`) de la fontanería
del motor: prólogo (usuario, hibernación, horario de silencio, herramientas MCP y disparador
activo), lectura y escritura de `kv_state`, entrega segura a Telegram («guardar y registrar solo
tras enviar») y registro en APScheduler.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
)
from zoneinfo import ZoneInfo

from apscheduler.triggers.base import BaseTrigger

from alfred.config import Settings
from alfred.memory.longterm import LongTermMemory

AlertFormat = Literal["html", "markdown"]
ButtonRow = Tuple[Tuple[str, str], ...]
StateCommit = Callable[[Mapping[str, str]], Mapping[str, str]]


def load_json_dict(raw: Optional[str]) -> Dict[str, Any]:
    """Deserializa un objeto JSON desde `kv_state`; ante ausencia o corrupción devuelve `{}`."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return dict(data) if isinstance(data, dict) else {}


def load_json_list(raw: Optional[str]) -> List[Any]:
    """Deserializa una lista JSON desde `kv_state`; ante ausencia o corrupción devuelve `[]`."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return list(data) if isinstance(data, list) else []


def load_int(raw: Optional[str], default: int = 0) -> int:
    """Convierte un entero almacenado en `kv_state`; ante ausencia o corrupción devuelve `default`."""
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def dump_json(data: Any, *, sort_keys: bool = False) -> str:
    """Serializa un valor a JSON UTF-8 estable para guardarlo en `kv_state`."""
    return json.dumps(data, ensure_ascii=False, sort_keys=sort_keys)


def tool_result_text(results: Iterable[Any], name: str) -> Optional[str]:
    """Devuelve el contenido del primer ToolResult no erróneo con ese nombre, o None."""
    for item in results:
        if getattr(item, "name", None) == name:
            return None if getattr(item, "is_error", False) else str(getattr(item, "content", ""))
    return None


@dataclass(frozen=True)
class WatchAlert:
    """Aviso individual listo para enviar al usuario.

    `state_updates` y `on_sent` solo se aplican si Telegram acepta el envío de este aviso:
    - `state_updates`: claves planas de `kv_state` a fijar tras entregar.
    - `on_sent`: transición pura sobre el estado recién leído de SQLite, para vigilantes con
      varios avisos que comparten una misma clave JSON (vencimientos, SM1).

    `record_text` sustituye a `text` en el historial de la conversación: lo usan los avisos que
    muestran texto escrito por terceros (GitHub), que no debe llegar al LLM.
    """

    text: str
    fmt: AlertFormat = "html"
    buttons: Tuple[ButtonRow, ...] = ()
    redact_record: bool = False
    record_text: Optional[str] = None
    state_updates: Mapping[str, str] = field(default_factory=dict)
    on_sent: Optional[StateCommit] = None

    def commit_updates(self, state: Mapping[str, str]) -> Dict[str, str]:
        """Calcula las claves de `kv_state` que deben persistirse tras enviar este aviso."""
        updates = dict(self.state_updates)
        if self.on_sent is not None:
            updates.update(self.on_sent(state))
        return updates


@dataclass(frozen=True)
class WatchOutcome:
    """Resultado de una revisión: cambios incondicionales de estado y avisos a entregar."""

    state_updates: Mapping[str, str] = field(default_factory=dict)
    alerts: Tuple[WatchAlert, ...] = ()


@dataclass(frozen=True)
class WatchContext:
    """Dependencias de lectura/ejecución que el motor entrega al vigilante en cada revisión."""

    settings: Settings
    tz: ZoneInfo
    orchestrator: Any = None
    mcp_manager: Any = None
    long_term_memory: Optional[LongTermMemory] = None
    tone: str = "jarvis"
    notify_billing_error: Optional[Callable[[Exception], Awaitable[None]]] = None


@dataclass(frozen=True)
class Watcher:
    """Definición declarativa de un vigilante periódico registrado en `ProactivityEngine`."""

    id: str
    name: str
    state_keys: Tuple[str, ...]
    trigger: Callable[[Settings, ZoneInfo], Optional[BaseTrigger]]
    check: Callable[[WatchContext, Mapping[str, str], datetime], Awaitable[WatchOutcome]]
    record_title: Optional[str] = None
    requires_user: bool = True
    required_mcp_tools: FrozenSet[str] = frozenset()
    run_while_sleeping: bool = True
    respects_quiet_hours: bool = True

    @property
    def history_title(self) -> str:
        """Título con el que se guarda el aviso en el historial de la conversación."""
        return self.record_title or self.name
