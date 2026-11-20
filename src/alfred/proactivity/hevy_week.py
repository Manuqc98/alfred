"""Datos de la revisión semanal de Hevy: rutinas planificadas y consultas de la semana.

El usuario organiza cada semana sus rutinas en una carpeta «Semana …» de Hevy (el plan
gratuito admite pocas rutinas). El viernes, tras el repaso, se borran las de esas carpetas
para planificar la siguiente; las rutinas fuera de ellas no se tocan.
"""

import re
from datetime import date
from typing import Any, Dict, List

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
