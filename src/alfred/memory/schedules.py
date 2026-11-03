"""Persistencia de tareas programadas y recordatorios en SQLite."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import aiosqlite


@dataclass
class ScheduledJob:
    """Tarea programada: recordatorio simple (`message`) o tarea con LLM (`prompt`)."""

    id: int
    title: str
    kind: str  # "once" (spec = fecha ISO) | "cron" (spec = expresión crontab)
    spec: str
    prompt: Optional[str] = None
    message: Optional[str] = None
    system_key: Optional[str] = None
    enabled: bool = True
    created_at: str = ""


def _row_to_job(row: aiosqlite.Row) -> ScheduledJob:
    return ScheduledJob(
        id=row["id"],
        title=row["title"],
        kind=row["kind"],
        spec=row["spec"],
        prompt=row["prompt"],
        message=row["message"],
        system_key=row["system_key"],
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
    )


async def add_job(
    db_path: Path,
    title: str,
    kind: str,
    spec: str,
    prompt: Optional[str] = None,
    message: Optional[str] = None,
    system_key: Optional[str] = None,
) -> ScheduledJob:
    """Inserta una tarea programada y devuelve el registro creado."""
    created_at = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            """
            INSERT INTO scheduled_jobs (title, kind, spec, prompt, message, system_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (title, kind, spec, prompt, message, system_key, created_at),
        )
        await db.commit()
        job_id = cursor.lastrowid or 0
    return ScheduledJob(
        id=job_id,
        title=title,
        kind=kind,
        spec=spec,
        prompt=prompt,
        message=message,
        system_key=system_key,
        created_at=created_at,
    )


async def get_job(db_path: Path, job_id: int) -> Optional[ScheduledJob]:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM scheduled_jobs WHERE id = ?;", (job_id,))
        row = await cursor.fetchone()
    return _row_to_job(row) if row else None


async def list_jobs(db_path: Path, enabled_only: bool = True) -> List[ScheduledJob]:
    query = "SELECT * FROM scheduled_jobs"
    if enabled_only:
        query += " WHERE enabled = 1"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(query + " ORDER BY id;")
        rows = await cursor.fetchall()
    return [_row_to_job(r) for r in rows]


async def set_job_enabled(db_path: Path, job_id: int, enabled: bool) -> bool:
    """Activa o desactiva una tarea. Devuelve False si no existe."""
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "UPDATE scheduled_jobs SET enabled = ? WHERE id = ?;", (int(enabled), job_id)
        )
        await db.commit()
        return cursor.rowcount > 0


async def system_job_exists(db_path: Path, system_key: str) -> bool:
    """Indica si una tarea de sistema ya fue sembrada (aunque esté desactivada)."""
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT 1 FROM scheduled_jobs WHERE system_key = ?;", (system_key,)
        )
        return await cursor.fetchone() is not None
