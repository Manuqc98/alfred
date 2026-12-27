"""Gestión de memoria conversacional y auditoría en SQLite local con aiosqlite."""

import asyncio
import copy
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, TypeVar
from weakref import WeakKeyDictionary

import aiosqlite

from alfred.llm.types import Message, Role, ToolCall, ToolResult

SQLITE_TIMEOUT_SECONDS = 15.0
SQLITE_CACHE_SIZE_KB = -16000  # 16 MiB de page cache en RAM por conexión
# Solo activado desde tests/conftest.py para evitar fsync por cada commit en BD temporales
_TEST_SYNCHRONOUS_OFF = False
_T = TypeVar("_T")


@dataclass
class _PooledConnection:
    conn: aiosqlite.Connection
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# Pool explícito por bucle de eventos (habilitado en on_post_init o `async with db_pool()`).
# Evita abrir/cerrar hilos OS y lanzar checkpoints WAL en cada consulta de producción sin
# dejar hilos `aiosqlite` huérfanos en scripts `asyncio.run(...)` o tests síncronos.
_POOLED_LOOPS: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[Path, _PooledConnection]] = (
    WeakKeyDictionary()
)
_POOL_OPEN_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()

_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_calls TEXT,
    tool_results TEXT,
    provider_meta TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,
    prompt TEXT,
    message TEXT,
    system_key TEXT UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- Consumo del LLM por petición (solo números, nunca contenido)
CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL,
    task TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at);

-- Datos del reloj enviados por la app «Alfred Salud» (ver alfred.health)
CREATE TABLE IF NOT EXISTS health_records (
    record_key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    type TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_health_records_day ON health_records(day, type);

-- Índice de texto completo sobre el contenido conversacional (user/assistant)
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
USING fts5(content, content='messages', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages
WHEN new.content IS NOT NULL BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages
WHEN old.content IS NOT NULL BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;

-- Índice híbrido del Segundo Cerebro (FTS5 + embeddings opcionales, ADR-033)
CREATE TABLE IF NOT EXISTS vault_files (
    rel_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    indexed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    embedding BLOB,
    embedding_model TEXT,
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    UNIQUE(rel_path, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_vault_chunks_path ON vault_chunks(rel_path);
CREATE INDEX IF NOT EXISTS idx_vault_chunks_model ON vault_chunks(embedding_model);

CREATE VIRTUAL TABLE IF NOT EXISTS vault_chunks_fts USING fts5(
    title,
    rel_path,
    heading,
    content,
    tokenize='unicode61 remove_diacritics 2'
);
"""


async def _configure_connection(db: aiosqlite.Connection) -> None:
    """Aplica los PRAGMA de conexión recomendados para WAL en cada apertura."""
    await db.execute(f"PRAGMA busy_timeout = {int(SQLITE_TIMEOUT_SECONDS * 1000)};")
    if _TEST_SYNCHRONOUS_OFF:
        await db.execute("PRAGMA synchronous=OFF;")
    else:
        await db.execute("PRAGMA synchronous=NORMAL;")
    await db.execute(f"PRAGMA cache_size = {SQLITE_CACHE_SIZE_KB};")
    await db.execute("PRAGMA temp_store=MEMORY;")


def enable_db_pool() -> None:
    """Activa el pool de conexiones SQLite persistentes para el bucle de eventos actual."""
    loop = asyncio.get_running_loop()
    _POOLED_LOOPS.setdefault(loop, {})
    _POOL_OPEN_LOCKS.setdefault(loop, asyncio.Lock())


async def close_db_connections(db_path: Optional[Path] = None) -> None:
    """Cierra y elimina conexiones persistentes del bucle actual (todas o solo `db_path`)."""
    loop = asyncio.get_running_loop()
    pool = _POOLED_LOOPS.get(loop)
    if pool is None:
        return
    if db_path is not None:
        key = db_path.resolve()
        entry = pool.pop(key, None)
        if entry is not None:
            async with entry.lock:
                await entry.conn.close()
        return
    entries = list(pool.values())
    pool.clear()
    _POOLED_LOOPS.pop(loop, None)
    _POOL_OPEN_LOCKS.pop(loop, None)
    for entry in entries:
        async with entry.lock:
            await entry.conn.close()


@asynccontextmanager
async def db_pool() -> AsyncIterator[None]:
    """Context manager que habilita el pool persistente y lo cierra limpiamente al salir."""
    enable_db_pool()
    try:
        yield
    finally:
        await close_db_connections()


@asynccontextmanager
async def connect_db(
    db_path: Path, *, row_factory: Any = None
) -> AsyncIterator[aiosqlite.Connection]:
    """Abre o reutiliza una conexión SQLite con PRAGMA de rendimiento y `busy_timeout`."""
    loop = asyncio.get_running_loop()
    pool = _POOLED_LOOPS.get(loop)
    if pool is not None:
        key = db_path.resolve()
        entry = pool.get(key)
        if entry is None:
            open_lock = _POOL_OPEN_LOCKS.setdefault(loop, asyncio.Lock())
            async with open_lock:
                entry = pool.get(key)
                if entry is None:
                    conn = await aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT_SECONDS)
                    try:
                        await _configure_connection(conn)
                    except Exception:
                        await conn.close()
                        raise
                    entry = _PooledConnection(conn=conn)
                    pool[key] = entry
        async with entry.lock:
            entry.conn.row_factory = row_factory
            try:
                yield entry.conn
            except Exception:
                if entry.conn.in_transaction:
                    await entry.conn.rollback()
                raise
            finally:
                entry.conn.row_factory = None
        return

    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT_SECONDS) as db:
        await _configure_connection(db)
        if row_factory is not None:
            db.row_factory = row_factory
        yield db


async def init_db(db_path: Path) -> None:
    """Inicializa el esquema de la base de datos si no existe y activa WAL."""
    async with connect_db(db_path) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        cursor = await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages_fts';"
        )
        fts_exists = await cursor.fetchone() is not None
        await db.executescript(_SCHEMA_DDL)
        if not fts_exists:
            await db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild');")
            await db.commit()


async def save_message(
    db_path: Path,
    message: Message,
    session_id: str = "default",
) -> None:
    """Persiste un mensaje en el historial SQLite."""
    tool_calls_json: Optional[str] = None
    if message.tool_calls:
        tool_calls_json = json.dumps(
            [
                {
                    "id": c.id,
                    "name": c.name,
                    "arguments": c.arguments,
                    "thought_signature": c.thought_signature,
                }
                for c in message.tool_calls
            ],
            ensure_ascii=False,
        )

    tool_results_json: Optional[str] = None
    if message.tool_results:
        tool_results_json = json.dumps(
            [
                {
                    "call_id": r.call_id,
                    "name": r.name,
                    "content": r.content,
                    "is_error": r.is_error,
                }
                for r in message.tool_results
            ],
            ensure_ascii=False,
        )

    provider_meta_json = (
        json.dumps(message.provider_meta, ensure_ascii=False) if message.provider_meta else None
    )

    created_at_iso = message.created_at.isoformat()

    async with connect_db(db_path) as db:
        await db.execute(
            """
            INSERT INTO messages (
                session_id, role, content, tool_calls, tool_results, provider_meta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (
                session_id,
                message.role.value,
                message.content,
                tool_calls_json,
                tool_results_json,
                provider_meta_json,
                created_at_iso,
            ),
        )
        await db.commit()


async def get_recent_messages(
    db_path: Path,
    limit: int = 50,
    session_id: str = "default",
) -> List[Message]:
    """Recupera los últimos 'limit' mensajes en orden cronológico."""
    messages: List[Message] = []

    async with connect_db(db_path, row_factory=aiosqlite.Row) as db:
        cursor = await db.execute(
            """
            SELECT role, content, tool_calls, tool_results, provider_meta, created_at
            FROM messages
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?;
            """,
            (session_id, limit),
        )
        rows = await cursor.fetchall()

    # Revertir para orden cronológico ascendente (antiguos primero)
    for row in reversed(list(rows)):
        role = Role(row["role"])
        content = row["content"]

        tool_calls: Optional[List[ToolCall]] = None
        if row["tool_calls"]:
            try:
                calls_data = json.loads(row["tool_calls"])
                tool_calls = [
                    ToolCall(
                        id=c["id"],
                        name=c["name"],
                        arguments=c.get("arguments", {}),
                        thought_signature=c.get("thought_signature"),
                    )
                    for c in calls_data
                ]
            except Exception:
                tool_calls = None

        tool_results: Optional[List[ToolResult]] = None
        if row["tool_results"]:
            try:
                results_data = json.loads(row["tool_results"])
                tool_results = [
                    ToolResult(
                        call_id=r["call_id"],
                        name=r["name"],
                        content=r["content"],
                        is_error=r.get("is_error", False),
                    )
                    for r in results_data
                ]
            except Exception:
                tool_results = None

        provider_meta = json.loads(row["provider_meta"]) if row["provider_meta"] else None

        try:
            created_at = datetime.fromisoformat(row["created_at"])
        except Exception:
            created_at = datetime.now(timezone.utc)

        messages.append(
            Message(
                role=role,
                content=content,
                tool_calls=tool_calls,
                tool_results=tool_results,
                provider_meta=provider_meta,
                created_at=created_at,
            )
        )

    return messages


async def clear_history(db_path: Path, session_id: str = "default") -> int:
    """Archiva la sesión activa renombrando session_id para no perder datos históricos."""
    archive_id = f"archived_{session_id}_{int(datetime.now(timezone.utc).timestamp())}"
    async with connect_db(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE messages
            SET session_id = ?
            WHERE session_id = ?;
            """,
            (archive_id, session_id),
        )
        await db.commit()
        return cursor.rowcount


async def get_state(db_path: Path, key: str) -> Optional[str]:
    """Lee un valor persistente del almacén clave-valor."""
    async with connect_db(db_path) as db:
        cursor = await db.execute("SELECT value FROM kv_state WHERE key = ?;", (key,))
        row = await cursor.fetchone()
    return row[0] if row else None


async def get_states(db_path: Path, keys: Sequence[str]) -> Dict[str, str]:
    """Lee varias claves de `kv_state` en una sola conexión (vacío para las ausentes)."""
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return {}
    placeholders = ", ".join("?" for _ in unique_keys)
    async with connect_db(db_path) as db:
        cursor = await db.execute(
            f"SELECT key, value FROM kv_state WHERE key IN ({placeholders});",
            tuple(unique_keys),
        )
        rows = await cursor.fetchall()
    found = {row[0]: row[1] or "" for row in rows}
    return {key: found.get(key, "") for key in unique_keys}


async def get_json_state(db_path: Path, key: str, default: _T) -> _T:
    """Lee un valor JSON de `kv_state` y devuelve una copia de `default` si falta o está corrupto."""
    raw = await get_state(db_path, key)
    if raw:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, type(default)) and not (
            isinstance(data, bool) and type(default) is int
        ):
            return data
    if isinstance(default, (dict, list)):
        return copy.deepcopy(default)
    return default


async def set_state(db_path: Path, key: str, value: str) -> None:
    """Guarda (o sobrescribe) un valor persistente en el almacén clave-valor."""
    await set_states(db_path, {key: value})


async def set_states(db_path: Path, values: Mapping[str, str]) -> None:
    """Guarda varias claves en `kv_state` en una sola conexión y transacción."""
    if not values:
        return
    now = datetime.now(timezone.utc).isoformat()
    async with connect_db(db_path) as db:
        await db.executemany(
            """
            INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
            """,
            [(key, value, now) for key, value in values.items()],
        )
        await db.commit()


def _to_fts_query(query: str) -> str:
    """Convierte texto libre en una consulta FTS5 segura (términos entrecomillados unidos por OR)."""
    terms = re.findall(r"\w{2,}", query.lower())
    return " OR ".join(f'"{t}"' for t in terms[:12])


async def search_messages(db_path: Path, query: str, limit: int = 8) -> List[Dict[str, Any]]:
    """Busca en todo el historial conversacional (incluidas sesiones archivadas)."""
    fts_query = _to_fts_query(query)
    if not fts_query:
        return []

    async with connect_db(db_path, row_factory=aiosqlite.Row) as db:
        cursor = await db.execute(
            """
            SELECT m.created_at, m.role, m.session_id,
                   snippet(messages_fts, 0, '«', '»', '…', 24) AS fragment
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            WHERE messages_fts MATCH ? AND m.role IN ('user', 'assistant')
            ORDER BY bm25(messages_fts)
            LIMIT ?;
            """,
            (fts_query, limit),
        )
        rows = await cursor.fetchall()

    return [
        {
            "date": row["created_at"][:16].replace("T", " "),
            "role": row["role"],
            "archived": row["session_id"].startswith("archived_"),
            "fragment": row["fragment"],
        }
        for row in rows
    ]
