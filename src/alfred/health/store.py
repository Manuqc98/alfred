"""Almacén de los datos de salud en `alfred.db` (tabla `health_records`, creada en `init_db`)."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from alfred.health.schema import HealthDay, HealthPayload
from alfred.memory.db import connect_db

# Hora (UTC) de la última recepción correcta, para /status
HEALTH_STATE_KEY = "health_last_received"

_Row = Tuple[str, str, str, str, Optional[str], str]


@dataclass(frozen=True)
class HealthRecord:
    day: date
    type: str  # day, resting_hr, hrv, sleep, exercise
    start: Optional[datetime]  # None en los agregados diarios
    end: Optional[datetime]
    data: Dict[str, Any]


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _rows_for_day(day: HealthDay) -> List[_Row]:
    key_day = day.date.isoformat()
    rows: List[_Row] = []

    totals: Dict[str, Any] = {}
    if day.steps is not None:
        totals["steps"] = day.steps
    if day.active_kcal is not None:
        totals["active_kcal"] = day.active_kcal
    if day.heart_rate is not None:
        totals["heart_rate"] = day.heart_rate.model_dump()
    if totals:
        rows.append((f"day|{key_day}", key_day, "day", key_day, None, json.dumps(totals)))

    for resting in day.resting_hr:
        moment = _utc(resting.time)
        rows.append(
            (
                f"resting_hr|{moment}",
                key_day,
                "resting_hr",
                moment,
                None,
                json.dumps({"bpm": resting.bpm}),
            )
        )
    for sample in day.hrv:
        moment = _utc(sample.time)
        rows.append(
            (
                f"hrv|{moment}",
                key_day,
                "hrv",
                moment,
                None,
                json.dumps({"rmssd_ms": sample.rmssd_ms}),
            )
        )
    for session in day.sleep:
        stages = [[s.stage, _utc(s.start), _utc(s.end)] for s in session.stages]
        start = _utc(session.start)
        rows.append(
            (
                f"sleep|{start}",
                key_day,
                "sleep",
                start,
                _utc(session.end),
                json.dumps({"stages": stages}),
            )
        )
    for exercise in day.exercise:
        start = _utc(exercise.start)
        rows.append(
            (
                f"exercise|{start}",
                key_day,
                "exercise",
                start,
                _utc(exercise.end),
                json.dumps({"type": exercise.type}),
            )
        )
    return rows


async def ingest(db_path: Path, payload: HealthPayload) -> Dict[str, int]:
    """Guarda los días recibidos y devuelve cuántos registros hay de cada tipo.

    Cada día recibido sustituye por completo al guardado: así se recogen también los datos
    corregidos o borrados en el móvil, y reenviar el mismo día no duplica nada.
    """
    rows = [row for day in payload.days for row in _rows_for_day(day)]
    async with connect_db(db_path) as db:
        await db.executemany(
            "DELETE FROM health_records WHERE day = ?;",
            [(day.date.isoformat(),) for day in payload.days],
        )
        await db.executemany(
            """
            INSERT OR REPLACE INTO health_records (record_key, day, type, start_at, end_at, data)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            rows,
        )
        await db.commit()
    return dict(Counter(row[2] for row in rows))


async def load_records(db_path: Path, first_day: date, last_day: date) -> List[HealthRecord]:
    """Registros de los días locales [first_day, last_day], en orden de día y de hora."""
    async with connect_db(db_path) as db:
        cursor = await db.execute(
            """
            SELECT day, type, start_at, end_at, data FROM health_records
            WHERE day BETWEEN ? AND ? ORDER BY day, start_at;
            """,
            (first_day.isoformat(), last_day.isoformat()),
        )
        fetched = await cursor.fetchall()
    records: List[HealthRecord] = []
    for day, kind, start_at, end_at, data in fetched:
        records.append(
            HealthRecord(
                day=date.fromisoformat(day),
                type=kind,
                start=None if kind == "day" else datetime.fromisoformat(start_at),
                end=datetime.fromisoformat(end_at) if end_at else None,
                data=json.loads(data),
            )
        )
    return records
