"""Tests para la memoria persistente en SQLite."""

import pytest

from alfred.llm.types import Message, Role, ToolCall, ToolResult
from alfred.memory.db import (
    clear_history,
    get_json_state,
    get_recent_messages,
    get_states,
    init_db,
    save_message,
    set_state,
    set_states,
)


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


@pytest.mark.asyncio
async def test_get_json_state_handles_missing_corrupt_wrong_type_and_returns_fresh_default(
    tmp_path,
):
    """get_json_state protege frente a ausencias, JSON corrupto, cambio de tipo y mutación del default."""
    db_file = tmp_path / "kv.db"
    await init_db(db_file)

    default_dict: dict[str, int] = {}
    first = await get_json_state(db_file, "missing", default_dict)
    assert first == {}
    first["x"] = 1
    assert default_dict == {}  # El default pasado no se muta

    await set_state(db_file, "corrupt", "{esto no es json")
    assert await get_json_state(db_file, "corrupt", {"k": 0}) == {"k": 0}

    await set_state(db_file, "wrong_type", '["una", "lista"]')
    assert await get_json_state(db_file, "wrong_type", {}) == {}
    assert await get_json_state(db_file, "wrong_type", []) == ["una", "lista"]

    await set_state(db_file, "bool_val", "true")
    assert await get_json_state(db_file, "bool_val", 0) == 0

    await set_state(db_file, "valid", '{"month": "2026-11", "level": 50}')
    assert await get_json_state(db_file, "valid", {}) == {"month": "2026-11", "level": 50}


@pytest.mark.asyncio
async def test_get_states_and_set_states_batch(tmp_path):
    """get_states y set_states leen y actualizan varias claves en lote conservando ausentes vacías."""
    db_file = tmp_path / "batch_kv.db"
    await init_db(db_file)

    assert await get_states(db_file, []) == {}
    await set_states(db_file, {"k1": "v1", "k2": "v2"})
    assert await get_states(db_file, ["k1", "k2", "missing", "k1"]) == {
        "k1": "v1",
        "k2": "v2",
        "missing": "",
    }
    await set_states(db_file, {"k2": "v2_new", "k3": "v3"})
    assert await get_states(db_file, ["k1", "k2", "k3"]) == {
        "k1": "v1",
        "k2": "v2_new",
        "k3": "v3",
    }
