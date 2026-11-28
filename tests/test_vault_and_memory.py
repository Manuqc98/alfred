"""Tests de captura en el vault, memoria a largo plazo, estado persistente y búsqueda FTS."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from alfred.llm.types import Message
from alfred.memory.db import (
    clear_history,
    get_state,
    init_db,
    save_message,
    search_messages,
    set_state,
)
from alfred.memory.longterm import LongTermMemory
from alfred.proactivity.due_dates import parse_due_dates
from alfred.vault.capture import VaultWriter, load_capture_routes

NOW = datetime(2026, 11, 3, 10, 15, tzinfo=ZoneInfo("Europe/Madrid"))


@pytest.fixture
def writer(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    return VaultWriter(
        vault, routes={"#idea": "02_Areas/Ideas.md"}, extra_notes=["03_Resources/Leer.md"]
    )


def test_append_to_daily_inbox_with_time(writer):
    written = writer.append("comprar pilas", now=NOW)
    assert written == "00_Inbox/2026-11-03.md"
    content = (writer.vault_path / written).read_text()
    assert content == "# 2026-11-03\n\n- 10:15 comprar pilas\n"

    writer.append("llamar a Ana", now=NOW)
    assert (writer.vault_path / written).read_text().endswith("- 10:15 llamar a Ana\n")


def test_append_routes_by_hashtag_and_explicit_note(writer):
    assert writer.append("app de recetas #idea", now=NOW) == "02_Areas/Ideas.md"
    assert writer.append("- [ ] [Post](https://x.y)", note="03_Resources/Leer.md") == (
        "03_Resources/Leer.md"
    )
    assert writer.pending_items("03_Resources/Leer.md") == ["[Post](https://x.y)"]
    assert writer.append("algo", note="00_Inbox/sub/Notas.md") == "00_Inbox/sub/Notas.md"


def test_append_without_confirmation_is_limited_to_capture_notes(writer):
    with pytest.raises(ValueError, match="vault_write_note"):
        writer.append("inyectado", note="01_Projects/Contrato.md")
    assert not (writer.vault_path / "01_Projects").exists()


@pytest.mark.parametrize(
    "bad_path",
    ["../fuera.md", "/etc/passwd.md", ".obsidian/app.md", "nota.txt", "a/../../b.md"],
)
def test_append_rejects_unsafe_paths(writer, bad_path):
    with pytest.raises(ValueError):
        writer.append("x", note=bad_path)


def test_append_rejects_empty_text(writer):
    with pytest.raises(ValueError):
        writer.append("   ")


def test_default_capture_routes_file():
    routes = load_capture_routes()
    assert "#idea" in routes and "#gasto" in routes


def test_long_term_memory_lifecycle(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    memory = LongTermMemory(vault, "02_Areas/Alfred", max_chars=400)
    memory.ensure_files()
    for name in ("USER.md", "MEMORY.md", "HEARTBEAT.md", "VENCIMIENTOS.md"):
        assert (vault / "02_Areas/Alfred" / name).exists()
    assert "gmail_list_unread" in memory.read_heartbeat()
    assert "- Eventos de Google Calendar" not in memory.read_heartbeat()
    # La plantilla de vencimientos solo trae el formato, dentro de un comentario
    assert "AAAA-MM-DD | Qué vence" in memory.read_due_dates()
    assert parse_due_dates(memory.read_due_dates(), date(2026, 11, 13)) == ([], 0)

    assert memory.add("user", "Trabaja en remoto los viernes").startswith("OK")
    assert "Sin cambios" in memory.add("user", "Trabaja en remoto los viernes")
    assert memory.replace("user", "los viernes", "lunes y viernes").startswith("OK")
    assert "lunes y viernes" in memory.read("user")
    assert memory.remove("user", "remoto").startswith("OK")
    assert "remoto" not in memory.read("user")

    assert "Error" in memory.replace("user", "no existe", "x")
    assert "límite" in memory.add("memory", "x" * 500)
    with pytest.raises(ValueError):
        memory.read("otro")


def test_ensure_files_never_overwrites(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Alfred").mkdir(parents=True)
    (vault / "Alfred" / "USER.md").write_text("mío")
    LongTermMemory(vault, "Alfred").ensure_files()
    assert (vault / "Alfred" / "USER.md").read_text() == "mío"


def test_ensure_files_without_vault_is_noop(tmp_path):
    LongTermMemory(tmp_path / "no_existe", "Alfred").ensure_files()
    assert not (tmp_path / "no_existe").exists()


def test_long_term_memory_restore(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    memory = LongTermMemory(vault, "02_Areas/Alfred")
    # Fichero inexistente antes del cambio → restaurar contenido vacío lo elimina
    assert memory.read("memory") == ""
    memory.add("memory", "Dato erróneo")
    assert "Dato erróneo" in memory.read("memory")
    memory.restore("memory", "")
    assert not (vault / "02_Areas/Alfred" / "MEMORY.md").exists()

    # Fichero existente → restaura exactamente el contenido anterior
    memory.ensure_files()
    before = memory.read("memory")
    memory.add("memory", "Dato temporal")
    assert "Dato temporal" in memory.read("memory")
    memory.restore("memory", before)
    assert memory.read("memory") == before


@pytest.mark.asyncio
async def test_kv_state_roundtrip(tmp_path):
    db = tmp_path / "kv.db"
    await init_db(db)
    assert await get_state(db, "tone") is None
    await set_state(db, "tone", "cercano")
    await set_state(db, "tone", "mentor")
    assert await get_state(db, "tone") == "mentor"


@pytest.mark.asyncio
async def test_search_messages_includes_archived_sessions(tmp_path):
    db = tmp_path / "fts.db"
    await init_db(db)
    await save_message(db, Message.user("Quiero renovar el pasaporte en diciembre"), "u")
    await save_message(db, Message.assistant(text="Anotado lo del pasaporte"), "u")
    await save_message(db, Message.user("Otra cosa sin relación"), "u")
    await clear_history(db, "u")
    await save_message(db, Message.user("¿Qué te dije del PASAPORTE?"), "u")

    results = await search_messages(db, "pasaporte")
    assert len(results) == 3
    assert any(r["archived"] for r in results)
    assert all("«" in r["fragment"] for r in results)
    assert await search_messages(db, "  ¿? ") == []


@pytest.mark.asyncio
async def test_fts_index_rebuilt_for_existing_databases(tmp_path):
    """Una BD creada antes del índice FTS se indexa al arrancar."""
    import aiosqlite

    db = tmp_path / "legacy.db"
    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
            "role TEXT NOT NULL, content TEXT, tool_calls TEXT, tool_results TEXT, "
            "provider_meta TEXT, created_at TEXT NOT NULL);"
        )
        await conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at) "
            "VALUES ('u', 'user', 'hablemos de la hipoteca', '2026-11-01T10:00:00');"
        )
        await conn.commit()

    await init_db(db)
    assert len(await search_messages(db, "hipoteca")) == 1


def test_plan_note_is_append_only_and_only_in_its_folder(tmp_path):
    """Única escritura fuera del inbox y las capturas (ADR-022): la nota semanal del plan."""
    import pytest

    vault = tmp_path / "vault"
    vault.mkdir()
    writer = VaultWriter(vault, routes={}, plan_dir="02_Areas/Gym")
    monday = date(2026, 11, 23)

    path = writer.append_plan_note(monday, "## Plan de la semana")
    assert path == "02_Areas/Gym/Planificacion_Semana_2026-11-23_a_2026-11-29.md"
    writer.append_plan_note(monday, "## Plan rehecho")
    text = (vault / path).read_text(encoding="utf-8")
    assert text.startswith("---\n") and text.count("---\n") == 2
    assert text.index("## Plan de la semana") < text.index("## Plan rehecho")
    # La carpeta del plan no abre la puerta a otras notas por la vía general
    with pytest.raises(ValueError):
        writer.append("algo", note="02_Areas/Gym/Gym.md")
    with pytest.raises(ValueError):
        VaultWriter(vault, routes={}).append_plan_note(monday, "x")


@pytest.mark.asyncio
async def test_init_db_enables_wal_and_concurrent_writes_do_not_lock(tmp_path):
    import asyncio

    from alfred.memory.db import connect_db

    db = tmp_path / "wal.db"
    await init_db(db)
    async with connect_db(db) as conn:
        cursor = await conn.execute("PRAGMA journal_mode;")
        assert (await cursor.fetchone())[0].lower() == "wal"

    await asyncio.gather(*(set_state(db, f"k{i}", str(i)) for i in range(25)))
    assert await get_state(db, "k24") == "24"
