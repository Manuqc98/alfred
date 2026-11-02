"""Tests para la memoria persistente en SQLite."""

import pytest

from norberto.llm.types import Message, Role, ToolCall, ToolResult
from norberto.memory.db import clear_history, get_recent_messages, init_db, save_message


@pytest.mark.asyncio
async def test_memory_lifecycle(tmp_path):
    """Verifica el ciclo completo de inicialización, guardado, recuperación y archivado."""
    db_file = tmp_path / "test_memory.db"
    await init_db(db_file)

    # 1. Guardar mensajes con herramientas
    tc = ToolCall(
        id="c1",
        name="vault_search",
        arguments={"query": "gimnasio"},
        thought_signature="sig_123",
    )
    tr = ToolResult(call_id="c1", name="vault_search", content="rutina.md")

    m1 = Message.user("Buscar mis notas de gimnasio")
    m2 = Message.assistant(text="Buscando...", tool_calls=[tc])
    m3 = Message.tool([tr])
    m4 = Message.assistant(text="He encontrado tu nota de rutina.")

    for m in (m1, m2, m3, m4):
        await save_message(db_file, m, session_id="user_123")

    # 2. Recuperar todos los mensajes (orden cronológico)
    history = await get_recent_messages(db_file, limit=10, session_id="user_123")
    assert len(history) == 4
    assert history[0].role == Role.USER
    assert history[0].content == "Buscar mis notas de gimnasio"
    assert history[1].role == Role.ASSISTANT
    assert len(history[1].tool_calls) == 1
    assert history[1].tool_calls[0].name == "vault_search"
    assert history[1].tool_calls[0].thought_signature == "sig_123"
    assert history[2].role == Role.TOOL
    assert history[2].tool_results[0].content == "rutina.md"
    assert history[3].content == "He encontrado tu nota de rutina."

    # 3. Comprobar límite de ventana reciente
    recent_two = await get_recent_messages(db_file, limit=2, session_id="user_123")
    assert len(recent_two) == 2
    assert recent_two[0].role == Role.TOOL
    assert recent_two[1].content == "He encontrado tu nota de rutina."

    # 4. Aislar sesiones
    other_session = await get_recent_messages(db_file, limit=10, session_id="user_999")
    assert len(other_session) == 0

    # 5. Archivar / Limpiar historial
    archived_count = await clear_history(db_file, session_id="user_123")
    assert archived_count == 4

    # Tras archivar, la sesión activa queda vacía
    cleared_history = await get_recent_messages(db_file, limit=10, session_id="user_123")
    assert len(cleared_history) == 0
