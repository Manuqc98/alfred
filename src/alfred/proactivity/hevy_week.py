"""Datos de la revisión semanal de Hevy: rutinas planificadas, consultas y cruce determinista.

El usuario organiza cada semana sus rutinas en una carpeta «Semana …» de Hevy (el plan
gratuito admite pocas rutinas). El viernes, tras el repaso, se borran las de esas carpetas
para planificar la siguiente; las rutinas fuera de ellas no se tocan.
"""

import json
import re
import unicodedata
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from alfred.gateway.formatting import WEEKDAYS_SHORT, spanish_number

WEEK_FOLDER_WORD = "semana"
_LEADING_SYMBOLS = re.compile(r"^\W+", re.UNICODE)
_DAY_NAMES: Dict[str, int] = {
    "lunes": 0,
    "lun": 0,
    "martes": 1,
    "mar": 1,
    "miercoles": 2,
    "mie": 2,
    "jueves": 3,
    "jue": 3,
    "viernes": 4,
    "vie": 4,
    "sabado": 5,
    "sab": 5,
    "domingo": 6,
    "dom": 6,
}
_DAY_PREFIX_RE = re.compile(
    r"^(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo"
    r"|lun|mar|mi[eé]|jue|vie|s[aá]b|dom)"
    r"(?:\s+\d{1,2}/\d{1,2})?\s*[—–\-:]\s*",
    re.IGNORECASE,
)
_DUPLICATE_DAY_PREFIX_RE = re.compile(
    r"^((?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\s+\d{1,2}/\d{1,2}\s*[—–\-:]\s*)\1+",
    re.IGNORECASE,
)
_TITLE_DAY_RE = re.compile(
    r"^\W*(lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\b",
    re.IGNORECASE,
)


def _fold(text: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or "").casefold())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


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


def sets_sql(monday: date) -> str:
    """Todas las series realizadas desde `monday`, para cruzar el plan con lo ejecutado."""
    return (
        "SELECT workout_date, workout_title, exercise_title, set_type, weight_kg, reps, duration_seconds "
        f"FROM workout_sets WHERE workout_date >= '{monday.isoformat()}' "
        "ORDER BY workout_date, row_order"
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
        lines.append(f"- {_dedup_title(routine.get('title'))}")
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


def _dedup_title(text: Any) -> str:
    """Colapsa prefijos repetidos como «Lunes 23/11 — Lunes 23/11 — Fuerza»."""
    cleaned = _clean_inline(text)
    return _DUPLICATE_DAY_PREFIX_RE.sub(r"\1", cleaned)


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


def _parse_iso_date(raw_date: Any) -> Optional[date]:
    text = str(raw_date or "").strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _format_day_label(raw_date: Any) -> str:
    day = _parse_iso_date(raw_date)
    if day is None:
        return str(raw_date or "").strip() or "Fecha desconocida"
    return f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d/%m}"


def _strip_day_prefixes(text: Any) -> str:
    """Elimina prefijos de día/fecha al inicio del título conservando el formato original."""
    cleaned = _dedup_title(text)
    while True:
        stripped = _DAY_PREFIX_RE.sub("", cleaned, count=1).strip()
        if stripped == cleaned or not stripped:
            break
        cleaned = stripped
    return cleaned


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
        title = _strip_day_prefixes(row.get("title") or "Entreno")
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


def _routine_weekday(title: str) -> Optional[int]:
    match = _TITLE_DAY_RE.match(title or "")
    if not match:
        return None
    return _DAY_NAMES.get(_fold(match.group(1)))


def _core_title(title: str) -> str:
    """Título sin prefijos de día/fecha para comparar rutinas y entrenos."""
    return _fold(_strip_day_prefixes(title))


def _fmt_kg(value: float) -> str:
    decimals = 1 if round(value, 1) % 1 else 0
    return spanish_number(value, decimals)


def _exercise_deviations(
    routine: Dict[str, Any], session_sets: Sequence[Dict[str, Any]]
) -> List[str]:
    """Compara cada ejercicio efectivo de la rutina planificada frente a las series hechas."""
    planned_exercises = [e for e in routine.get("exercises") or [] if isinstance(e, dict)]
    if not planned_exercises or not session_sets:
        return []

    by_title: Dict[str, List[Dict[str, Any]]] = {}
    for row in session_sets:
        key = _fold(row.get("exercise_title"))
        if key:
            by_title.setdefault(key, []).append(row)

    notes: List[str] = []
    for ex in planned_exercises:
        raw_sets = [s for s in ex.get("sets") or [] if isinstance(s, dict)]
        plan_work = [s for s in raw_sets if s.get("indicator", s.get("type")) != "warmup"]
        if not plan_work:
            continue

        display_name = _clean_inline(ex.get("es_title") or ex.get("title") or "Ejercicio")
        candidates = {_fold(ex.get("title")), _fold(ex.get("es_title"))} - {""}
        matched_rows: List[Dict[str, Any]] = []
        for cand in candidates:
            if cand in by_title:
                matched_rows = by_title[cand]
                break
        if not matched_rows:
            notes.append(f"{display_name} (omitido)")
            continue

        done_work = [r for r in matched_rows if str(r.get("set_type") or "normal") != "warmup"]
        if len(done_work) < len(plan_work):
            notes.append(f"{display_name} ({len(done_work)}/{len(plan_work)} series)")
            continue

        plan_weights = [_as_float(s.get("weight_kg")) for s in plan_work]
        plan_max_w = max((w for w in plan_weights if w is not None and w > 0), default=0.0)
        done_weights = [_as_float(r.get("weight_kg")) for r in done_work]
        done_max_w = max((w for w in done_weights if w is not None and w > 0), default=0.0)

        if plan_max_w > 0 and done_max_w + 1e-6 < plan_max_w:
            notes.append(
                f"{display_name} ({_fmt_kg(done_max_w)} kg frente a {_fmt_kg(plan_max_w)} kg)"
            )
            continue

        plan_reps = [
            int(round(r)) for r in (_as_float(s.get("reps")) for s in plan_work) if r and r > 0
        ]
        done_reps = [
            int(round(r)) for r in (_as_float(r.get("reps")) for r in done_work) if r and r > 0
        ]
        if plan_reps and done_reps and sum(done_reps) < sum(plan_reps):
            reps_txt = "+".join(str(r) for r in done_reps)
            notes.append(f"{display_name} ({reps_txt} reps frente a {sum(plan_reps)} planificadas)")
    return notes


def _match_workout_for_routine(
    routine: Dict[str, Any],
    workouts: Sequence[Dict[str, Any]],
    used_indices: set[int],
    sets_by_workout: Dict[Tuple[str, str], List[Dict[str, Any]]],
    monday: Optional[date],
) -> Optional[int]:
    """Empareja una rutina planificada con un entreno realizado (fecha+título, fecha, título o ejercicios)."""
    title = _dedup_title(routine.get("title") or "")
    core = _core_title(title)
    weekday = _routine_weekday(title)
    target_date = monday + timedelta(days=weekday) if monday and weekday is not None else None

    def _same_day(row: Dict[str, Any]) -> bool:
        if weekday is None:
            return False
        day = _parse_iso_date(row.get("workout_date"))
        if day is None:
            return False
        return (target_date is not None and day == target_date) or day.weekday() == weekday

    # 1. Mismo día y mismo título base
    if weekday is not None and core:
        for idx, row in enumerate(workouts):
            if (
                idx not in used_indices
                and _same_day(row)
                and _core_title(str(row.get("title") or "")) == core
            ):
                return idx

    # 2. Mismo día de la semana / fecha exacta
    if weekday is not None:
        for idx, row in enumerate(workouts):
            if idx not in used_indices and _same_day(row):
                return idx

    # 3. Mismo título base (solo cuando la rutina no especifica día o no hubo entreno ese día
    #    y el entreno no pertenece al día de otra rutina, útil si se movió la sesión de día)
    if core:
        for idx, row in enumerate(workouts):
            if idx not in used_indices and _core_title(str(row.get("title") or "")) == core:
                return idx

    # 4. Respaldo por solapamiento de ejercicios (solo si la rutina no especifica día)
    if weekday is None:
        plan_names = {
            name
            for ex in routine.get("exercises") or []
            if isinstance(ex, dict)
            for name in (_fold(ex.get("title")), _fold(ex.get("es_title")))
            if name
        }
        if plan_names:
            best_idx: Optional[int] = None
            best_overlap = 0
            for idx, row in enumerate(workouts):
                if idx in used_indices:
                    continue
                key = (str(row.get("workout_date") or "")[:10], str(row.get("title") or ""))
                done_names = {_fold(r.get("exercise_title")) for r in sets_by_workout.get(key, [])}
                overlap = len(plan_names & done_names)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_idx = idx
            if best_idx is not None and best_overlap >= 2:
                return best_idx

    return None


def format_plan_vs_actual(
    planned: Optional[List[Dict[str, Any]]],
    workouts_rows: Optional[List[Dict[str, Any]]],
    sets_rows: Optional[List[Dict[str, Any]]] = None,
    monday: Optional[date] = None,
    *,
    today: Optional[date] = None,
) -> Optional[str]:
    """Cruce determinista entre rutinas planificadas en «Semana …» y lo registrado en Hevy."""
    if planned is None:
        return None
    if not planned:
        return ""
    if workouts_rows is None:
        return "- ⚠️ No he podido contrastar el plan porque falló la consulta de entrenos."

    sets_by_workout: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in sets_rows or []:
        key = (str(row.get("workout_date") or "")[:10], str(row.get("workout_title") or ""))
        sets_by_workout.setdefault(key, []).append(row)

    ordered = sorted(
        planned,
        key=lambda r: (
            _routine_weekday(_dedup_title(r.get("title") or "")) is None,
            _routine_weekday(_dedup_title(r.get("title") or "")) or 0,
            _dedup_title(r.get("title") or ""),
        ),
    )

    # Primero emparejamos las que coinciden en fecha exacta para que un entreno movido de día
    # no robe el sitio de otra rutina con el mismo título base (p. ej. dos sesiones «Fuerza»)
    used: set[int] = set()
    matched: Dict[int, int] = {}
    for pos, routine in enumerate(ordered):
        title = _dedup_title(routine.get("title") or "")
        weekday = _routine_weekday(title)
        if weekday is None:
            continue
        target_date = monday + timedelta(days=weekday) if monday else None
        for idx, row in enumerate(workouts_rows):
            if idx in used:
                continue
            day = _parse_iso_date(row.get("workout_date"))
            if day is not None and (
                (target_date and day == target_date) or day.weekday() == weekday
            ):
                matched[pos] = idx
                used.add(idx)
                break

    for pos, routine in enumerate(ordered):
        if pos in matched:
            continue
        match_idx = _match_workout_for_routine(
            routine, workouts_rows, used, sets_by_workout, monday
        )
        if match_idx is not None:
            matched[pos] = match_idx
            used.add(match_idx)

    completed_clean: List[str] = []
    completed_with_diffs: List[str] = []
    missed: List[str] = []
    upcoming: List[str] = []

    for pos, routine in enumerate(ordered):
        title = _dedup_title(routine.get("title") or "Rutina")
        match_idx = matched.get(pos)
        if match_idx is None:
            weekday = _routine_weekday(title)
            target_date = (
                monday + timedelta(days=weekday) if monday and weekday is not None else None
            )
            if today is not None and target_date is not None and target_date > today:
                upcoming.append(f"- ⏳ **Pendiente:** {title}")
            else:
                missed.append(f"- ❌ **No realizada:** {title}")
            continue
        workout = workouts_rows[match_idx]
        key = (str(workout.get("workout_date") or "")[:10], str(workout.get("title") or ""))
        diffs = _exercise_deviations(routine, sets_by_workout.get(key, []))
        if diffs:
            completed_with_diffs.append(f"- ⚠️ **{title}:** " + "; ".join(diffs))
        else:
            completed_clean.append(title)

    if not missed and not completed_with_diffs and not upcoming:
        return f"- ✅ Cumplimiento completo ({len(ordered)}/{len(ordered)} sesiones planificadas)."

    lines: List[str] = []
    if completed_clean:
        noun = "Completada" if len(completed_clean) == 1 else "Completadas"
        lines.append(f"- ✅ **{noun} según plan:** " + " · ".join(completed_clean))
    lines.extend(completed_with_diffs)
    lines.extend(missed)
    lines.extend(upcoming)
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
    *,
    plan_vs_actual: Optional[str] = None,
) -> str:
    """Ensambla el informe semanal de Hevy: hechos exactos en código + análisis breve de IA."""
    sections = [
        f"🏋️ **Entrenos realizados**\n{format_week_workouts(workouts_rows)}",
        f"🏆 **Nuevos récords**\n{format_new_records(exercises_rows)}",
    ]
    if plan_vs_actual and plan_vs_actual.strip():
        sections.append(f"📋 **Plan frente a lo hecho**\n{plan_vs_actual.strip()}")
    if analysis and analysis.strip():
        sections.append(analysis.strip())
    if cleanup:
        sections.append(cleanup)
    if vault_notes:
        sections.append(vault_notes)
    return "\n\n".join(sections)
