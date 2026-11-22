"""Datos de la revisión semanal de Hevy: rutinas planificadas y consultas de la semana.

El usuario organiza cada semana sus rutinas en una carpeta «Semana …» de Hevy (el plan
gratuito admite pocas rutinas). El viernes, tras el repaso, se borran las de esas carpetas
para planificar la siguiente; las rutinas fuera de ellas no se tocan.
"""

import json
import re
from datetime import date
from typing import Any, Dict, List, Optional

from alfred.gateway.formatting import WEEKDAYS_SHORT, spanish_number

WEEK_FOLDER_WORD = "semana"
_LEADING_SYMBOLS = re.compile(r"^\W+", re.UNICODE)


def is_week_folder(title: str) -> bool:
    """«🏐 Semana 09/11–15/11 — …» o «Semana 3» sí; «Fijas» o «Mis semanas» no."""
    return _LEADING_SYMBOLS.sub("", title or "").lower().startswith(WEEK_FOLDER_WORD)


def _items(data: Any, key: str) -> List[Dict[str, Any]]:
    if isinstance(data, dict):
        data = data.get(key, [])
    return [item for item in data or [] if isinstance(item, dict)]


def week_folders(folders: Any) -> List[Dict[str, Any]]:
    """Carpetas «Semana …» con id válido (salidas de hevy_get_folders)."""
    return [
        f
        for f in _items(folders, "routine_folders")
        if is_week_folder(str(f.get("title", ""))) and f.get("id") is not None
    ]


def week_routines(folders: Any, routines: Any) -> List[Dict[str, Any]]:
    """Rutinas guardadas en carpetas «Semana …» (salidas de hevy_get_folders y hevy_list_routines)."""
    week_ids = {f.get("id") for f in week_folders(folders)}
    return [
        r for r in _items(routines, "routines") if r.get("folder_id") in week_ids and r.get("id")
    ]


def workouts_sql(monday: date) -> str:
    return (
        "SELECT workout_date, title, duration_minutes, total_sets, total_volume_kg "
        f"FROM workouts WHERE workout_date >= '{monday.isoformat()}' ORDER BY start_time"
    )


def exercises_sql(monday: date) -> str:
    """Por ejercicio: lo de la semana frente al mejor 1RM estimado de antes (marcas personales)."""
    since = monday.isoformat()
    return (
        "SELECT p.exercise_title, COUNT(*) AS sesiones, MAX(p.top_weight_kg) AS peso_max_semana, "
        "MAX(p.best_session_1rm_kg) AS mejor_1rm_semana, "
        "(SELECT ROUND(MAX(s.estimated_1rm_kg), 1) FROM workout_sets s WHERE s.exercise_title = p.exercise_title "
        f"AND s.workout_date < '{since}') AS mejor_1rm_antes "
        f"FROM v_exercise_session_progression p WHERE p.workout_date >= '{since}' "
        "GROUP BY p.exercise_title ORDER BY p.exercise_title"
    )


def _planned_sets(exercise: Dict[str, Any]) -> str:
    """«4 series, hasta 87,5 kg × 5» con las series de una rutina de hevy_list_routines."""
    sets = [s for s in exercise.get("sets") or [] if isinstance(s, dict)]
    work = [s for s in sets if s.get("indicator", s.get("type")) != "warmup"]
    count = len(work) or exercise.get("sets_count")
    if not count:
        return ""
    text = f"{count} series"
    weighted = [s for s in work if s.get("weight_kg")]
    if weighted:
        top = max(weighted, key=lambda s: float(s["weight_kg"]))
        weight = f"{float(top['weight_kg']):g}".replace(".", ",")
        text += f", hasta {weight} kg" + (f" × {top['reps']}" if top.get("reps") else "")
    return text


def plan_summary(routines: List[Dict[str, Any]]) -> str:
    """Resumen legible de lo planificado: título, ejercicios, series y carga de cada rutina."""
    lines: List[str] = []
    for routine in routines:
        lines.append(f"- {routine.get('title')}")
        for exercise in routine.get("exercises") or []:
            name = exercise.get("es_title") or exercise.get("title")
            sets = _planned_sets(exercise)
            lines.append(f"  - {name}" + (f" ({sets})" if sets else ""))
    return "\n".join(lines) or "(no había rutinas planificadas en carpetas «Semana …»)"


def _unwrap_external(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("<untrusted_external_content") and stripped.endswith(
        "</untrusted_external_content>"
    ):
        first_nl = stripped.find("\n")
        last_close = stripped.rfind("\n</untrusted_external_content>")
        if first_nl != -1 and last_close > first_nl:
            return stripped[first_nl + 1 : last_close]
    return stripped


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean_inline(text: Any) -> str:
    return " ".join(str(text or "").split())


def parse_sql_rows(raw: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Extrae las filas JSON de `hevy_query_sql`, o None si la consulta falló."""
    if not raw:
        return None
    body = _unwrap_external(raw)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        return [row for row in data["rows"] if isinstance(row, dict)]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return None


def _format_day_label(raw_date: Any) -> str:
    text = str(raw_date or "").strip()
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return text or "Fecha desconocida"
    return f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d/%m}"


def format_week_workouts(
    rows: Optional[List[Dict[str, Any]]],
    *,
    empty_text: str = "Sin entrenamientos registrados esta semana.",
) -> str:
    """Lista determinista de sesiones registradas en Hevy."""
    if rows is None:
        return "- ⚠️ No he podido consultar los entrenamientos de Hevy."
    if not rows:
        return f"- {empty_text}"

    lines: List[str] = []
    for row in rows:
        day_label = _format_day_label(row.get("workout_date"))
        title = _clean_inline(row.get("title") or "Entreno")
        stats: List[str] = []
        duration = _as_float(row.get("duration_minutes"))
        if duration is not None and duration > 0:
            stats.append(f"{int(round(duration))} min")
        sets = _as_float(row.get("total_sets"))
        if sets is not None and sets > 0:
            stats.append(f"{int(round(sets))} series")
        volume = _as_float(row.get("total_volume_kg"))
        if volume is not None and volume > 0:
            stats.append(f"{spanish_number(volume)} kg")
        suffix = f": {' · '.join(stats)}" if stats else ""
        lines.append(f"- **{day_label} — {title}**{suffix}")
    return "\n".join(lines)


def find_new_records(rows: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Detecta récords estrictos: `mejor_1rm_semana > mejor_1rm_antes` con `mejor_1rm_antes > 0`.

    Ignora ejercicios hechos por primera vez (`mejor_1rm_antes` nulo o 0) y empates a 1 decimal.
    """
    if not rows:
        return []
    records: List[Dict[str, Any]] = []
    for row in rows:
        week_1rm = _as_float(row.get("mejor_1rm_semana"))
        prev_1rm = _as_float(row.get("mejor_1rm_antes"))
        if week_1rm is None or prev_1rm is None or prev_1rm <= 0:
            continue
        week_rounded = round(week_1rm, 1)
        prev_rounded = round(prev_1rm, 1)
        if week_rounded > prev_rounded:
            records.append(
                {
                    "exercise": _clean_inline(row.get("exercise_title") or "Ejercicio"),
                    "week_1rm": week_rounded,
                    "prev_1rm": prev_rounded,
                    "delta": round(week_rounded - prev_rounded, 1),
                    "top_weight": _as_float(row.get("peso_max_semana")),
                }
            )
    return sorted(records, key=lambda r: (-float(r["delta"]), str(r["exercise"])))


def format_new_records(
    rows: Optional[List[Dict[str, Any]]],
) -> str:
    """Formatea los nuevos récords personales calculados en código."""
    if rows is None:
        return "- ⚠️ No he podido comprobar los récords de la semana."
    records = find_new_records(rows)
    if not records:
        return "- Sin nuevos récords esta semana."
    lines: List[str] = []
    for rec in records:
        week_txt = spanish_number(float(rec["week_1rm"]), 1)
        prev_txt = spanish_number(float(rec["prev_1rm"]), 1)
        delta_txt = spanish_number(float(rec["delta"]), 1)
        extra = ""
        top = rec.get("top_weight")
        if isinstance(top, (int, float)) and top > 0:
            decimals = 1 if round(float(top), 1) % 1 else 0
            extra = f"; máx. {spanish_number(float(top), decimals)} kg"
        lines.append(
            f"- **{rec['exercise']}**: 1RM est. {week_txt} kg "
            f"(+{delta_txt} kg sobre {prev_txt} kg{extra})"
        )
    return "\n".join(lines)


def format_hevy_weekly_report(
    workouts_rows: Optional[List[Dict[str, Any]]],
    exercises_rows: Optional[List[Dict[str, Any]]],
    analysis: Optional[str],
    cleanup: str,
    vault_notes: str,
) -> str:
    """Ensambla el informe semanal de Hevy: hechos exactos en código + análisis breve de IA."""
    sections = [
        f"🏋️ **Entrenos realizados**\n{format_week_workouts(workouts_rows)}",
        f"🏆 **Nuevos récords**\n{format_new_records(exercises_rows)}",
    ]
    if analysis and analysis.strip():
        sections.append(analysis.strip())
    if cleanup:
        sections.append(cleanup)
    if vault_notes:
        sections.append(vault_notes)
    return "\n\n".join(sections)
