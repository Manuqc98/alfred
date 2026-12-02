"""Registro del consumo de la API del LLM en SQLite (solo números, nunca contenido)."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

from alfred.memory.db import connect_db


@dataclass
class TaskUsage:
    requests: int = 0
    cost_usd: float = 0.0


@dataclass
class UsageSummary:
    """Consumo agregado desde una fecha."""

    requests: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    first_at: Optional[datetime] = None
    by_task: Dict[str, TaskUsage] = field(default_factory=dict)


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


async def record_llm_usage(
    db_path: Path,
    *,
    model: str,
    task: str,
    prompt_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    cost_usd: float,
    at: Optional[datetime] = None,
) -> None:
    """Guarda el consumo de una petición al LLM."""
    async with connect_db(db_path) as db:
        await db.execute(
            """
            INSERT INTO llm_usage
                (created_at, model, task, prompt_tokens, cached_tokens, output_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (
                _utc_iso(at or datetime.now(timezone.utc)),
                model,
                task,
                prompt_tokens,
                cached_tokens,
                output_tokens,
                cost_usd,
            ),
        )
        await db.commit()


async def get_usage_summary(db_path: Path, since: datetime) -> UsageSummary:
    """Suma el consumo registrado desde `since` (fecha con zona horaria)."""
    summary = UsageSummary()
    async with connect_db(db_path) as db:
        cursor = await db.execute(
            """
            SELECT task, COUNT(*), SUM(prompt_tokens), SUM(cached_tokens), SUM(output_tokens),
                   SUM(cost_usd), MIN(created_at)
            FROM llm_usage WHERE created_at >= ? GROUP BY task;
            """,
            (_utc_iso(since),),
        )
        rows = await cursor.fetchall()
    for task, requests, prompt, cached, output, cost, first in rows:
        summary.requests += requests
        summary.prompt_tokens += prompt or 0
        summary.cached_tokens += cached or 0
        summary.output_tokens += output or 0
        summary.cost_usd += cost or 0.0
        first_at = datetime.fromisoformat(first)
        if summary.first_at is None or first_at < summary.first_at:
            summary.first_at = first_at
        summary.by_task[task] = TaskUsage(requests=requests, cost_usd=cost or 0.0)
    return summary
