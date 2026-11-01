"""Tests para el registro de acciones y cola de aprobación."""

import time
from norberto.llm.types import ToolCall
from norberto.security.approval import ActionRegistry, PendingAction
from norberto.security.permissions import PermissionLevel


def test_action_registry_register_and_pop():
    """Verifica el ciclo de registro, consulta y extracción de una acción."""
    registry = ActionRegistry(expiration_seconds=10.0)

    call = ToolCall(id="c1", name="vault_write_note", arguments={"path": "test.md"})
    action = registry.register(
        tool_call=call,
        permission=PermissionLevel.CONFIRM,
        session_id="user_123",
    )

    assert action.id.startswith("act_")
    assert registry.get(action.id) is not None

    popped = registry.pop(action.id)
    assert popped is not None
    assert popped.tool_call.name == "vault_write_note"

    # Una vez extraída, no debe estar en el registro
    assert registry.get(action.id) is None


def test_action_registry_expiration():
    """Verifica que las acciones expiren automáticamente tras el tiempo límite."""
    registry = ActionRegistry(expiration_seconds=0.1)

    call = ToolCall(id="c2", name="test_tool", arguments={})
    action = registry.register(
        tool_call=call,
        permission=PermissionLevel.CONFIRM,
        session_id="user_123",
    )

    # Esperar expiración
    time.sleep(0.15)
    assert registry.get(action.id) is None
