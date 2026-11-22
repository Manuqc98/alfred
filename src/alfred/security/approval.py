"""Registro y gestión de acciones pendientes de autorización por el usuario."""

import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from alfred.llm.types import ToolCall, ToolResult
from alfred.security.permissions import PermissionLevel


@dataclass
class PendingAction:
    """Acción que ha sido interceptada por el Permission Gate a la espera de confirmación."""

    id: str
    tool_call: ToolCall
    permission: PermissionLevel
    session_id: str
    tone: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    step: int = 1  # 1: inicial, 2: confirmación destructiva final
    completed_results: List[ToolResult] = field(default_factory=list)
    remaining_calls: List[ToolCall] = field(default_factory=list)


class ActionRegistry:
    """Almacén en memoria de acciones pendientes con expiración automática (10 min)."""

    def __init__(self, expiration_seconds: float = 600.0) -> None:
        self.expiration_seconds = expiration_seconds
        self._actions: Dict[str, PendingAction] = {}

    def _cleanup_expired(self) -> None:
        """Elimina acciones que hayan superado el tiempo de expiración."""
        now = time.time()
        expired = [
            action_id
            for action_id, act in self._actions.items()
            if (now - act.created_at) > self.expiration_seconds
        ]
        for aid in expired:
            self._actions.pop(aid, None)

    def register(
        self,
        tool_call: ToolCall,
        permission: PermissionLevel,
        session_id: str,
        tone: Optional[str] = None,
        completed_results: Optional[List[ToolResult]] = None,
        remaining_calls: Optional[List[ToolCall]] = None,
    ) -> PendingAction:
        """Registra una nueva acción y devuelve su objeto con ID único."""
        self._cleanup_expired()
        action_id = f"act_{uuid.uuid4().hex[:8]}"
        action = PendingAction(
            id=action_id,
            tool_call=tool_call,
            permission=permission,
            session_id=session_id,
            tone=tone,
            completed_results=completed_results or [],
            remaining_calls=remaining_calls or [],
        )
        self._actions[action_id] = action
        return action

    def get(self, action_id: str) -> Optional[PendingAction]:
        """Recupera una acción pendiente si no ha expirado."""
        self._cleanup_expired()
        return self._actions.get(action_id)

    def pop(self, action_id: str) -> Optional[PendingAction]:
        """Extrae y elimina una acción una vez procesada."""
        self._cleanup_expired()
        return self._actions.pop(action_id, None)

    def discard_session(self, session_id: str) -> int:
        """Invalida todas las acciones pendientes de una sesión (p. ej. botones ignorados)."""
        stale = [aid for aid, act in self._actions.items() if act.session_id == session_id]
        for aid in stale:
            self._actions.pop(aid, None)
        return len(stale)

    def get_by_session(self, session_id: str) -> Optional[PendingAction]:
        """Recupera la acción pendiente más reciente para una sesión específica."""
        self._cleanup_expired()
        for act in reversed(list(self._actions.values())):
            if act.session_id == session_id:
                return act
        return None


@dataclass
class MemorySnapshot:
    """Instantánea previa de USER.md / MEMORY.md para poder deshacer cambios con un toque."""

    id: str
    session_id: str
    files: Dict[str, str]
    created_at: float = field(default_factory=time.time)


class MemoryUndoRegistry:
    """Almacén en memoria de instantáneas de memoria a largo plazo (30 min, un solo uso)."""

    def __init__(self, expiration_seconds: float = 1800.0, max_entries: int = 50) -> None:
        self.expiration_seconds = expiration_seconds
        self.max_entries = max_entries
        self._snapshots: Dict[str, MemorySnapshot] = {}

    def _cleanup(self) -> None:
        now = time.time()
        expired = [
            sid
            for sid, snap in self._snapshots.items()
            if (now - snap.created_at) > self.expiration_seconds
        ]
        for sid in expired:
            self._snapshots.pop(sid, None)
        while len(self._snapshots) > self.max_entries:
            oldest = next(iter(self._snapshots))
            self._snapshots.pop(oldest, None)

    def register(self, session_id: str, files: Dict[str, str]) -> MemorySnapshot:
        """Guarda las versiones anteriores de los ficheros modificados en un turno."""
        self._cleanup()
        snap_id = f"mem_{uuid.uuid4().hex[:8]}"
        snap = MemorySnapshot(id=snap_id, session_id=session_id, files=dict(files))
        self._snapshots[snap_id] = snap
        self._cleanup()
        return snap

    def pop(self, snap_id: str) -> Optional[MemorySnapshot]:
        """Extrae y consume una instantánea si sigue vigente."""
        self._cleanup()
        return self._snapshots.pop(snap_id, None)
