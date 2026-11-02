"""Módulo de seguridad y control de permisos de Alfred."""

from alfred.security.approval import ActionRegistry, PendingAction
from alfred.security.permissions import PermissionGate, PermissionLevel

__all__ = ["PermissionGate", "PermissionLevel", "ActionRegistry", "PendingAction"]
