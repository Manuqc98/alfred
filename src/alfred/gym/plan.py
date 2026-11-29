"""Plan semanal de gimnasio: esquema, validación en código y lo que se crea a partir de él.

El modelo devuelve el plan en JSON y nada se crea en Hevy ni en Calendar sin pasar antes
por `validate_plan`. Todo lo que ve el usuario (mensaje y nota) sale del plan validado.
"""

import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from alfred.gateway.formatting import escape_html

WEEKDAYS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
INDICATORS = frozenset({"normal", "warmup", "dropset", "failure"})
FOCUSES = ("pierna", "torso", "mixto")
LOWER_BODY = frozenset({"quadriceps", "hamstrings", "glutes", "calves", "adductors", "abductors"})
UPPER_BODY = frozenset(
    {"chest", "shoulders", "triceps", "biceps", "lats", "upper_back", "traps", "forearms"}
)
# Del foco de la sesión, al menos esta parte de las series efectivas de tren inferior o superior
FOCUS_SHARE = 0.6
# Series efectivas de cada sesión frente a la mediana de ese día de la semana en el historial
VOLUME_RANGE = (0.8, 1.3)
DELOAD_MIN = 0.5
# Peso de trabajo frente a la mejor serie reciente del mismo ejercicio
LOAD_RANGE = (0.5, 1.10)
EXERCISES_PER_SESSION = (3, 12)
SETS_PER_EXERCISE = (1, 8)
SESSION_MINUTES = (30, 150)
MAX_TEXT = {"title": 60, "notes": 300, "folder_focus": 50}
GYM_COLOR_ID = "1"
_SESSION_DAY_PREFIX = re.compile(
    r"^(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)"
    r"(?:\s+\d{1,2}/\d{1,2})?\s*[—–\-:]\s*",
    re.IGNORECASE,
)


def _strip_day_prefix(title: str) -> str:
    """Quita prefijos de día/fecha repetidos («Lunes 30/11 — Fuerza» → «Fuerza»)."""
    cleaned = title.strip()
    while True:
        stripped = _SESSION_DAY_PREFIX.sub("", cleaned, count=1).strip()
        if stripped == cleaned or not stripped:
            return cleaned
        cleaned = stripped


class PlanError(ValueError):
    """El JSON del modelo no tiene la forma del plan."""


@dataclass
class PlanSet:
    indicator: str = "normal"
    weight_kg: Optional[float] = None
    reps: Optional[int] = None
    duration_seconds: Optional[int] = None
    distance_meters: Optional[float] = None


@dataclass
class PlanExercise:
    template_id: str
    sets: List[PlanSet]
    rest_seconds: int = 90
    notes: str = ""


@dataclass
class PlanSession:
    date: date
    start: time
    end: time
    title: str
    focus: str
    exercises: List[PlanExercise]
    notes: str = ""


@dataclass
class WeekPlan:
    folder_focus: str
    sessions: List[PlanSession]
    notes: str = ""
    deload: bool = False
    deload_reason: str = ""


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    title: str
    es_title: str
    muscle_group: str
    exercise_type: str
    equipment: str = ""
    is_custom: bool = False

    @property
    def name(self) -> str:
        return self.es_title or self.title


@dataclass(frozen=True)
class HistorySet:
    """Una serie del historial de Hevy (el título del ejercicio va en inglés)."""

    workout_date: date
    exercise_title: str
    set_type: str
    weight_kg: Optional[float]
    reps: Optional[int]


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    summary: str
    start: Optional[datetime]  # None en los eventos de día completo
    end: Optional[datetime]
    day: date
    location: str = ""


@dataclass
class PlanningContext:
    monday: date
    catalog: Dict[str, CatalogEntry]
    history: List[HistorySet]
    events: List[CalendarEvent]
    tz: Any
    today: Optional[date] = None
    max_routines: int = 4
    other_routines: int = 0
    event_margin_minutes: int = 45
    match_keywords: Sequence[str] = ("partido",)
    ignore_event_ids: Set[str] = field(default_factory=set)


# ----------------------------------------------------------------------------------------
# Lectura del JSON
# ----------------------------------------------------------------------------------------


def _number(value: Any, label: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{label}: tiene que ser un número.")
    if value < 0:
        raise PlanError(f"{label}: no puede ser negativo.")
    return float(value)


def _integer(value: Any, label: str) -> Optional[int]:
    number = _number(value, label)
    return None if number is None else int(round(number))


def _text(value: Any, label: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PlanError(f"{label}: tiene que ser texto.")
    value = value.strip()
    if len(value) > limit:
        raise PlanError(f"{label}: como mucho {limit} caracteres.")
    return value


def _clock(value: Any, label: str) -> time:
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        raise PlanError(f"{label}: hora con formato HH:MM.") from None


def parse_plan(data: Any) -> WeekPlan:
    """Convierte el JSON del modelo en un WeekPlan o lanza PlanError con el motivo."""
    if not isinstance(data, dict):
        raise PlanError("El plan tiene que ser un objeto JSON.")
    raw_sessions = data.get("sessions")
    if not isinstance(raw_sessions, list) or not raw_sessions:
        raise PlanError("Falta `sessions` con al menos una sesión.")
    sessions: List[PlanSession] = []
    for s_index, raw in enumerate(raw_sessions, start=1):
        where = f"Sesión {s_index}"
        if not isinstance(raw, dict):
            raise PlanError(f"{where}: tiene que ser un objeto.")
        try:
            day = date.fromisoformat(str(raw.get("date")))
        except ValueError:
            raise PlanError(f"{where}: `date` con formato AAAA-MM-DD.") from None
        focus = raw.get("focus")
        if focus not in FOCUSES:
            raise PlanError(f"{where}: `focus` tiene que ser uno de {', '.join(FOCUSES)}.")
        raw_exercises = raw.get("exercises")
        if not isinstance(raw_exercises, list):
            raise PlanError(f"{where}: falta la lista `exercises`.")
        exercises: List[PlanExercise] = []
        for e_index, raw_ex in enumerate(raw_exercises, start=1):
            ex_where = f"{where}, ejercicio {e_index}"
            if not isinstance(raw_ex, dict) or not isinstance(raw_ex.get("template_id"), str):
                raise PlanError(f"{ex_where}: falta `template_id`.")
            raw_sets = raw_ex.get("sets")
            if not isinstance(raw_sets, list):
                raise PlanError(f"{ex_where}: falta la lista `sets`.")
            sets: List[PlanSet] = []
            for set_index, raw_set in enumerate(raw_sets, start=1):
                set_where = f"{ex_where}, serie {set_index}"
                if not isinstance(raw_set, dict):
                    raise PlanError(f"{set_where}: tiene que ser un objeto.")
                indicator = raw_set.get("indicator", "normal")
                if indicator not in INDICATORS:
                    raise PlanError(f"{set_where}: `indicator` no válido ({indicator}).")
                sets.append(
                    PlanSet(
                        indicator=indicator,
                        weight_kg=_number(raw_set.get("weight_kg"), set_where),
                        reps=_integer(raw_set.get("reps"), set_where),
                        duration_seconds=_integer(raw_set.get("duration_seconds"), set_where),
                        distance_meters=_number(raw_set.get("distance_meters"), set_where),
                    )
                )
            exercises.append(
                PlanExercise(
                    template_id=raw_ex["template_id"].strip(),
                    sets=sets,
                    rest_seconds=_integer(raw_ex.get("rest_seconds"), ex_where) or 0,
                    notes=_text(raw_ex.get("notes"), f"{ex_where}, notes", MAX_TEXT["notes"]),
                )
            )
        sessions.append(
            PlanSession(
                date=day,
                start=_clock(raw.get("start"), f"{where}, start"),
                end=_clock(raw.get("end"), f"{where}, end"),
                title=_strip_day_prefix(
                    _text(raw.get("title"), f"{where}, title", MAX_TEXT["title"])
                ),
                focus=focus,
                exercises=exercises,
                notes=_text(raw.get("notes"), f"{where}, notes", MAX_TEXT["notes"]),
            )
        )
    return WeekPlan(
        folder_focus=_text(data.get("folder_focus"), "folder_focus", MAX_TEXT["folder_focus"]),
        sessions=sessions,
        notes=_text(data.get("notes"), "notes", MAX_TEXT["notes"]),
        deload=bool(data.get("deload", False)),
        deload_reason=_text(data.get("deload_reason"), "deload_reason", MAX_TEXT["notes"]),
    )


# ----------------------------------------------------------------------------------------
# Validación
# ----------------------------------------------------------------------------------------


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def session_label(session: PlanSession) -> str:
    return f"{WEEKDAYS[session.date.weekday()]} {session.date:%d/%m}"


def working_sets(exercise: PlanExercise) -> List[PlanSet]:
    return [s for s in exercise.sets if s.indicator != "warmup"]


def _set_problem(entry: CatalogEntry, plan_set: PlanSet) -> Optional[str]:
    """Qué le falta a una serie según el tipo de ejercicio de Hevy, o None si está bien."""
    kind = entry.exercise_type
    if kind == "weight_reps":
        if not plan_set.reps or not plan_set.weight_kg:
            return "necesita `weight_kg` mayor que 0 y `reps`"
    elif kind in ("reps_only", "bodyweight_reps", "bodyweight_assisted_reps"):
        if not plan_set.reps:
            return "necesita `reps`"
    elif kind in ("duration", "weight_duration"):
        if not plan_set.duration_seconds:
            return "necesita `duration_seconds`"
    elif kind == "distance_duration":
        if not plan_set.duration_seconds and not plan_set.distance_meters:
            return "necesita `duration_seconds` o `distance_meters`"
    elif kind == "short_distance_weight":
        if not plan_set.distance_meters:
            return "necesita `distance_meters`"
    elif not (plan_set.reps or plan_set.duration_seconds or plan_set.distance_meters):
        return "necesita `reps`, `duration_seconds` o `distance_meters`"
    return None


def reference_sets(history: Iterable[HistorySet]) -> Dict[int, float]:
    """Mediana de series efectivas por sesión según el día de la semana (0 = lunes)."""
    per_day: Dict[date, int] = {}
    for row in history:
        if row.set_type != "warmup":
            per_day[row.workout_date] = per_day.get(row.workout_date, 0) + 1
    by_weekday: Dict[int, List[int]] = {}
    for day, count in per_day.items():
        by_weekday.setdefault(day.weekday(), []).append(count)
    result = {weekday: statistics.median(counts) for weekday, counts in by_weekday.items()}
    if per_day:
        result[-1] = statistics.median(per_day.values())  # cualquier día, a falta del mismo
    return result


def best_weights(history: Iterable[HistorySet]) -> Dict[str, float]:
    """Mejor peso de trabajo de cada ejercicio (por su título en inglés)."""
    best: Dict[str, float] = {}
    for row in history:
        if row.set_type != "warmup" and row.weight_kg:
            best[row.exercise_title] = max(best.get(row.exercise_title, 0.0), row.weight_kg)
    return best


def match_days(events: Iterable[CalendarEvent], keywords: Sequence[str]) -> Set[date]:
    folded = [_fold(k) for k in keywords if k.strip()]
    return {e.day for e in events if any(k in _fold(e.summary) for k in folded)}


def _fmt_kg(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def validate_plan(plan: WeekPlan, ctx: PlanningContext) -> List[str]:
    """Errores del plan, legibles para devolvérselos al modelo. Vacío si se puede crear."""
    errors: List[str] = []
    sunday = ctx.monday + timedelta(days=6)
    free_slots = ctx.max_routines - ctx.other_routines
    if len(plan.sessions) > free_slots:
        errors.append(
            f"Hay {len(plan.sessions)} sesiones y Hevy solo admite {free_slots} rutinas más "
            f"(máximo {ctx.max_routines}, {ctx.other_routines} ya ocupadas fuera de las semanas)."
        )
    if not plan.folder_focus:
        errors.append("Falta `folder_focus`: el foco de la semana para el nombre de la carpeta.")
    if plan.deload and not plan.deload_reason:
        errors.append("`deload` necesita `deload_reason` con el dato que lo justifica.")

    references = reference_sets(ctx.history)
    bests = best_weights(ctx.history)
    matches = match_days(ctx.events, ctx.match_keywords)
    margin = timedelta(minutes=ctx.event_margin_minutes)
    seen_days: Set[date] = set()

    for session in plan.sessions:
        label = session_label(session)
        if not ctx.monday <= session.date <= sunday:
            errors.append(
                f"{label}: la fecha cae fuera de la semana {ctx.monday:%d/%m}–{sunday:%d/%m}."
            )
        elif ctx.today and session.date < ctx.today:
            errors.append(f"{label}: ese día ya ha pasado.")
        if session.date in seen_days:
            errors.append(f"{label}: ya hay otra sesión ese día.")
        seen_days.add(session.date)
        if session.date in matches:
            errors.append(f"{label}: es día de partido; ese día no hay gimnasio.")
        elif session.date + timedelta(days=1) in matches and session.focus == "pierna":
            errors.append(f"{label}: es la víspera de un partido; nada de pierna pesada.")
        if not session.title:
            errors.append(f"{label}: falta `title`.")

        start = datetime.combine(session.date, session.start, tzinfo=ctx.tz)
        end = datetime.combine(session.date, session.end, tzinfo=ctx.tz)
        minutes = (end - start).total_seconds() / 60
        if not SESSION_MINUTES[0] <= minutes <= SESSION_MINUTES[1]:
            errors.append(
                f"{label}: la sesión dura {minutes:.0f} min; tiene que durar entre "
                f"{SESSION_MINUTES[0]} y {SESSION_MINUTES[1]}."
            )
        for event in ctx.events:
            if event.id in ctx.ignore_event_ids or event.start is None or event.end is None:
                continue
            if start < event.end + margin and event.start < end + margin:
                errors.append(
                    f"{label}: {session.start:%H:%M}–{session.end:%H:%M} choca con «{event.summary}» "
                    f"({event.start:%H:%M}–{event.end:%H:%M}); deja {ctx.event_margin_minutes} min "
                    "de margen para el desplazamiento y la ducha."
                )

        count = len(session.exercises)
        if not EXERCISES_PER_SESSION[0] <= count <= EXERCISES_PER_SESSION[1]:
            errors.append(
                f"{label}: tiene {count} ejercicios; entre {EXERCISES_PER_SESSION[0]} y "
                f"{EXERCISES_PER_SESSION[1]}."
            )
        used: Set[str] = set()
        lower = upper = total_working = 0
        for exercise in session.exercises:
            entry = ctx.catalog.get(exercise.template_id)
            if entry is None:
                errors.append(
                    f"{label}: `{exercise.template_id}` no existe en el catálogo; usa solo ids de "
                    "la lista de ejercicios."
                )
                continue
            if exercise.template_id in used:
                errors.append(
                    f"{label}: «{entry.name}» aparece dos veces. Cada movimiento con su propio "
                    "ejercicio; nunca uno distinto con una nota."
                )
            used.add(exercise.template_id)
            if not SETS_PER_EXERCISE[0] <= len(exercise.sets) <= SETS_PER_EXERCISE[1]:
                errors.append(
                    f"{label}: «{entry.name}» tiene {len(exercise.sets)} series; entre "
                    f"{SETS_PER_EXERCISE[0]} y {SETS_PER_EXERCISE[1]}."
                )
            for number, plan_set in enumerate(exercise.sets, start=1):
                problem = _set_problem(entry, plan_set)
                if problem:
                    errors.append(f"{label}: «{entry.name}», serie {number}: {problem}.")
            work = working_sets(exercise)
            total_working += len(work)
            if entry.muscle_group in LOWER_BODY:
                lower += len(work)
            elif entry.muscle_group in UPPER_BODY:
                upper += len(work)
            best = bests.get(entry.title)
            weights = [s.weight_kg for s in work if s.weight_kg]
            if entry.exercise_type in ("weight_reps", "weight_duration") and best and weights:
                top = max(weights)
                low, high = LOAD_RANGE
                if not low * best <= top <= high * best:
                    errors.append(
                        f"{label}: «{entry.name}» a {_fmt_kg(top)} kg; su mejor serie reciente es "
                        f"de {_fmt_kg(best)} kg, así que el peso de trabajo tiene que estar entre "
                        f"{_fmt_kg(round(low * best, 1))} y {_fmt_kg(round(high * best, 1))} kg."
                    )

        sided = lower + upper
        if session.focus == "pierna" and sided and lower / sided < FOCUS_SHARE:
            errors.append(
                f"{label}: el foco es pierna pero solo {lower} de {sided} series son de tren "
                "inferior. Cambia los ejercicios o el foco y el título."
            )
        if session.focus == "torso" and sided and upper / sided < FOCUS_SHARE:
            errors.append(
                f"{label}: el foco es torso pero solo {upper} de {sided} series son de tren "
                "superior. Cambia los ejercicios o el foco y el título."
            )

        reference = references.get(session.date.weekday(), references.get(-1))
        if reference:
            low = (DELOAD_MIN if plan.deload else VOLUME_RANGE[0]) * reference
            high = VOLUME_RANGE[1] * reference
            if not low <= total_working <= high:
                errors.append(
                    f"{label}: {total_working} series efectivas; las sesiones recientes de ese "
                    f"día rondan las {reference:g}, así que tienen que ser entre {low:.0f} y "
                    f"{high:.0f}"
                    + ("" if plan.deload else " (o marca `deload` con su motivo)")
                    + "."
                )
    return errors


# ----------------------------------------------------------------------------------------
# Lo que se crea y lo que ve el usuario
# ----------------------------------------------------------------------------------------


def next_monday(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def week_monday(text: str, today: date) -> date:
    """«actual» (o «esta») = esta semana; cualquier otra cosa, la que viene."""
    folded = text.strip().lower()
    if folded in ("actual", "esta", "current", "this"):
        return today - timedelta(days=today.weekday())
    return next_monday(today)


def week_label(monday: date) -> str:
    return f"{monday:%d/%m}–{monday + timedelta(days=6):%d/%m}"


def folder_title(plan: WeekPlan, monday: date) -> str:
    return f"🏐 Semana {week_label(monday)} — {plan.folder_focus}"


def routine_title(session: PlanSession) -> str:
    return f"{session_label(session)} — {session.title}"


def routine_payload(session: PlanSession) -> List[Dict[str, Any]]:
    """`exercises_json` de hevy_create_routine, construido en código desde el plan validado."""
    payload: List[Dict[str, Any]] = []
    for exercise in session.exercises:
        sets: List[Dict[str, Any]] = []
        for plan_set in exercise.sets:
            item: Dict[str, Any] = {"indicator": plan_set.indicator}
            for key in ("weight_kg", "reps", "duration_seconds", "distance_meters"):
                value = getattr(plan_set, key)
                if value is not None:
                    item[key] = value
            sets.append(item)
        payload.append(
            {
                "exercise_template_id": exercise.template_id,
                "rest_seconds": exercise.rest_seconds,
                "notes": exercise.notes,
                "sets": sets,
            }
        )
    return payload


def _set_text(plan_set: PlanSet) -> str:
    parts: List[str] = []
    if plan_set.weight_kg:
        parts.append(f"{_fmt_kg(plan_set.weight_kg)} kg")
    if plan_set.reps:
        parts.append(f"×{plan_set.reps}" if parts else f"{plan_set.reps} reps")
    if plan_set.duration_seconds:
        parts.append(f"{plan_set.duration_seconds} s")
    if plan_set.distance_meters:
        parts.append(f"{_fmt_kg(plan_set.distance_meters)} m")
    return " ".join(parts).replace(" ×", "×")


def _format_set_group(sets: Sequence[PlanSet]) -> str:
    texts = [_set_text(s) for s in sets if _set_text(s)]
    if not texts:
        return ""
    if len(set(texts)) == 1:
        first = sets[0]
        if first.weight_kg and first.reps:
            return f"{len(sets)}×{first.reps} @ {_fmt_kg(first.weight_kg)} kg"
        return f"{len(sets)} × {texts[0]}" if len(sets) > 1 else texts[0]
    return " · ".join(texts)


def sets_text(exercise: PlanExercise) -> str:
    """«3×5 @ 87,5 kg (+1 calentamiento)» o las series de calentamiento si no hay efectivas."""
    work = working_sets(exercise)
    warmups = [s for s in exercise.sets if s.indicator == "warmup"]
    if not work:
        warm_body = _format_set_group(warmups)
        tag = f"calentamiento{'s' if len(warmups) > 1 else ''}"
        return f"{warm_body} ({tag})" if warm_body else f"{len(warmups)} {tag}"
    body = _format_set_group(work)
    if len(work) == 1 and not (work[0].weight_kg and work[0].reps):
        body = f"1 × {body}" if body else body
    if warmups:
        body += f" (+{len(warmups)} calentamiento{'s' if len(warmups) > 1 else ''})"
    return body


def _exercise_name(catalog: Dict[str, CatalogEntry], template_id: str) -> str:
    entry = catalog.get(template_id)
    return entry.name if entry else template_id


def plan_message(
    plan: WeekPlan,
    monday: date,
    catalog: Dict[str, CatalogEntry],
    created: Dict[str, Any],
) -> str:
    """Resumen en HTML de lo que se creó de verdad (y de lo que falló)."""
    lines = [f"🏋️ <b>Semana {week_label(monday)}</b> — {escape_html(plan.folder_focus)}"]
    if plan.deload:
        lines.append(f"🔻 Semana de descarga: {escape_html(plan.deload_reason)}")
    if plan.notes:
        lines.append(f"<i>{escape_html(plan.notes)}</i>")
    routines = created.get("routines", {})
    events = created.get("events", {})
    for index, session in enumerate(plan.sessions):
        key = str(index)
        marks = ("" if key in routines else " ⚠️ sin rutina en Hevy") + (
            "" if key in events else " ⚠️ sin evento en Calendar"
        )
        lines.append(
            f"\n<b>{session_label(session)} · {session.start:%H:%M}–{session.end:%H:%M}</b> — "
            f"{escape_html(session.title)}{marks}"
        )
        if session.notes:
            lines.append(f"<i>{escape_html(session.notes)}</i>")
        for exercise in session.exercises:
            name = escape_html(_exercise_name(catalog, exercise.template_id))
            lines.append(f"• {name}: {escape_html(sets_text(exercise))}")
    for problem in created.get("errors", []):
        lines.append(f"\n⚠️ {escape_html(problem)}")
    return "\n".join(lines)


def plan_note(
    plan: WeekPlan,
    monday: date,
    catalog: Dict[str, CatalogEntry],
    created: Dict[str, Any],
    generated_at: datetime,
    model: str,
    redone: bool = False,
) -> str:
    """Markdown de la nota «Planificacion_Semana_…» con el plan y los ids creados.

    Al rehacer la semana se añade otra sección a la misma nota: nunca se sobrescribe.
    """
    sunday = monday + timedelta(days=6)
    heading = (
        f"Plan rehecho el {generated_at:%d/%m %H:%M}"
        if redone
        else f"Plan de la semana {week_label(monday)}"
    )
    lines = [
        f"## {heading} — {plan.folder_focus}",
        "",
        f"- Generado: {generated_at:%d/%m/%Y %H:%M} por el planificador de Alfred ({model}).",
        f"- Carpeta de Hevy: `{created.get('folder_id', '—')}`",
    ]
    if plan.deload:
        lines.append(f"- Semana de descarga: {plan.deload_reason}")
    if plan.notes:
        lines.append(f"- Notas: {plan.notes}")
    lines += ["", "| Día | Hora | Rutina | Foco |", "| :--- | :--- | :--- | :--- |"]
    for session in plan.sessions:
        lines.append(
            f"| {session_label(session)} | {session.start:%H:%M}–{session.end:%H:%M} | "
            f"{session.title} | {session.focus} |"
        )
    for index, session in enumerate(plan.sessions):
        key = str(index)
        lines += [
            "",
            f"### {routine_title(session)}",
            "",
            f"- Rutina de Hevy: `{created.get('routines', {}).get(key, 'no creada')}`",
            f"- Evento de Calendar: `{created.get('events', {}).get(key, 'no creado')}`",
        ]
        if session.notes:
            lines.append(f"- Objetivo: {session.notes}")
        lines.append("")
        for number, exercise in enumerate(session.exercises, start=1):
            name = _exercise_name(catalog, exercise.template_id)
            line = (
                f"{number}. {name} (`{exercise.template_id}`) — Descanso {exercise.rest_seconds} s: "
                f"{sets_text(exercise)}"
            )
            if exercise.notes:
                line += f". {exercise.notes}"
            lines.append(line)
    lines.append("")
    lines.append(f"<!-- Semana del {monday.isoformat()} al {sunday.isoformat()} -->")
    return "\n".join(lines) + "\n"
