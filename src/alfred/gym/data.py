"""Datos del planificador de gimnasio: lectura de las herramientas y texto para el modelo.

Funciones puras: lo que el código necesita para validar (catálogo, historial, eventos) y su
versión compacta para el prompt.
"""

import unicodedata
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from alfred.gym.plan import CalendarEvent, CatalogEntry, HistorySet

_WEEKDAYS_SHORT = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def items(data: Any, *keys: str) -> List[Dict[str, Any]]:
    """La lista de objetos de una salida de herramienta, venga sola o dentro de una clave."""
    if isinstance(data, dict):
        for key in keys:
            if isinstance(data.get(key), list):
                data = data[key]
                break
    return [item for item in data or [] if isinstance(item, dict)] if isinstance(data, list) else []


def history_sql(since: date) -> str:
    """Cada serie de las sesiones desde `since`, en el orden en que se hicieron."""
    return (
        "SELECT w.workout_date, w.start_time, w.title AS workout_title, w.duration_minutes, "
        "s.row_order, s.exercise_title, s.exercise_notes, s.set_type, s.weight_kg, s.reps, "
        "s.duration_seconds, s.distance_km FROM workouts w "
        "JOIN workout_sets s ON s.workout_id = w.workout_id "
        f"WHERE w.workout_date >= '{since.isoformat()}' ORDER BY w.start_time, s.row_order"
    )


def parse_catalog(data: Any) -> Dict[str, CatalogEntry]:
    """Catálogo de hevy_exercise_catalog indexado por id."""
    catalog: Dict[str, CatalogEntry] = {}
    for item in items(data, "exercises"):
        template_id = str(item.get("id") or "").strip()
        if not template_id:
            continue
        catalog[template_id] = CatalogEntry(
            id=template_id,
            title=str(item.get("title") or ""),
            es_title=str(item.get("es_title") or ""),
            muscle_group=str(item.get("muscle_group") or ""),
            exercise_type=str(item.get("exercise_type") or ""),
            equipment=str(item.get("equipment") or ""),
            is_custom=bool(item.get("is_custom")),
        )
    return catalog


def _float(value: Any) -> Optional[float]:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def parse_history(rows: Iterable[Dict[str, Any]]) -> List[HistorySet]:
    sets: List[HistorySet] = []
    for row in rows:
        try:
            day = date.fromisoformat(str(row.get("workout_date")))
        except ValueError:
            continue
        reps = _float(row.get("reps"))
        sets.append(
            HistorySet(
                workout_date=day,
                exercise_title=str(row.get("exercise_title") or ""),
                set_type=str(row.get("set_type") or "normal"),
                weight_kg=_float(row.get("weight_kg")),
                reps=None if reps is None else int(reps),
            )
        )
    return sets


def _fmt(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def _row_set(row: Dict[str, Any]) -> str:
    weight, reps = _float(row.get("weight_kg")), _float(row.get("reps"))
    seconds, km = _float(row.get("duration_seconds")), _float(row.get("distance_km"))
    if weight and reps:
        text = f"{_fmt(weight)}×{int(reps)}"
    elif reps:
        text = f"{int(reps)} reps"
    elif seconds:
        text = f"{int(seconds)} s"
    elif km:
        text = f"{_fmt(km)} km"
    else:
        text = "—"
    if seconds and (weight or reps):
        text += f" en {int(seconds)} s"
    return text + (" cal" if row.get("set_type") == "warmup" else "")


def history_text(rows: Sequence[Dict[str, Any]]) -> str:
    """Una línea por sesión y otra por ejercicio con todas sus series."""
    sessions: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("start_time") or row.get("workout_date")), str(row.get("workout_title")))
        sessions.setdefault(key, []).append(row)
    lines: List[str] = []
    for (_, title), session_rows in sessions.items():
        first = session_rows[0]
        try:
            day = date.fromisoformat(str(first.get("workout_date")))
            when = f"{day.isoformat()} ({_WEEKDAYS[day.weekday()]})"
        except ValueError:
            when = str(first.get("workout_date"))
        minutes = _float(first.get("duration_minutes"))
        lines.append(f"{when} «{title}»" + (f" — {int(minutes)} min" if minutes else ""))
        exercises: Dict[str, List[Dict[str, Any]]] = {}
        for row in session_rows:
            exercises.setdefault(str(row.get("exercise_title")), []).append(row)
        for name, ex_rows in exercises.items():
            note = next((str(r["exercise_notes"]) for r in ex_rows if r.get("exercise_notes")), "")
            line = f"  - {name}: " + ", ".join(_row_set(r) for r in ex_rows)
            lines.append(line + (f" («{note[:80]}»)" if note else ""))
    return "\n".join(lines) or "(sin sesiones registradas en estas semanas)"


def catalog_text(catalog: Dict[str, CatalogEntry], used_titles: Iterable[str]) -> str:
    """Primero los ejercicios que ya hace y después el resto, por grupo muscular."""
    used = set(used_titles)

    def line(entry: CatalogEntry) -> str:
        parts = [
            entry.id,
            entry.name,
            entry.title,
            entry.muscle_group,
            entry.exercise_type,
            entry.equipment,
        ]
        return " | ".join(parts) + (" | personalizado" if entry.is_custom else "")

    known = sorted((e for e in catalog.values() if e.title in used), key=lambda e: e.name)
    rest = sorted(
        (e for e in catalog.values() if e.title not in used),
        key=lambda e: (e.muscle_group, e.name),
    )
    lines = ["Ya los hace:"] + [line(e) for e in known] + ["", "Resto:"] + [line(e) for e in rest]
    return "\n".join(lines)


def parse_events(data: Any, tz: Any) -> List[CalendarEvent]:
    events: List[CalendarEvent] = []
    for item in items(data, "events"):
        raw_start, raw_end = str(item.get("start") or ""), str(item.get("end") or "")
        try:
            if len(raw_start) == 10:
                day = date.fromisoformat(raw_start)
                start = end = None
            else:
                start = datetime.fromisoformat(raw_start).astimezone(tz)
                end = datetime.fromisoformat(raw_end).astimezone(tz) if raw_end else start
                day = start.date()
        except ValueError:
            continue
        events.append(
            CalendarEvent(
                id=str(item.get("id") or ""),
                summary=str(item.get("summary") or ""),
                start=start,
                end=end,
                day=day,
                location=str(item.get("location") or ""),
            )
        )
    return events


def calendar_text(events: Sequence[CalendarEvent]) -> str:
    lines: List[str] = []
    for event in sorted(
        events, key=lambda e: (e.day, e.start.time() if e.start else datetime.min.time())
    ):
        when = f"{_WEEKDAYS_SHORT[event.day.weekday()]} {event.day:%d/%m}"
        hours = (
            f"{event.start:%H:%M}–{event.end:%H:%M}" if event.start and event.end else "todo el día"
        )
        line = f"- {when} {hours} · {event.summary}"
        lines.append(line + (f" · {event.location}" if event.location else ""))
    return "\n".join(lines) or "(sin eventos esa semana)"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).strip()


def extract_section(text: str, heading: str) -> str:
    """La sección de Markdown cuyo título empieza por `heading`, hasta el siguiente del mismo nivel."""
    wanted = _fold(heading)
    lines = text.splitlines()
    level: Optional[int] = None
    picked: List[str] = []
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            title = _fold(stripped[hashes:])
            if level is None and title.startswith(wanted):
                level = hashes
            elif level is not None and hashes <= level:
                break
        if level is not None:
            picked.append(line)
    return "\n".join(picked).strip()
