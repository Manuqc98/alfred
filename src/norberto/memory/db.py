"""Gestión de memoria conversacional y auditoría en SQLite local con aiosqlite."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import aiosqlite

from norberto.llm.types import Message, Role, ToolCall, ToolResult


async def init_db(db_path: Path) -> None:
    """Inicializa el esquema de la base de datos si no existe."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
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
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
            """
        )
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

    async with aiosqlite.connect(db_path) as db:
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

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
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
    async with aiosqlite.connect(db_path) as db:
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
