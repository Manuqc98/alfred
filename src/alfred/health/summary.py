"""Resúmenes en código de los datos del reloj para el briefing y las revisiones semanales.

Solo producen cifras y etiquetas de tablas fijas: ningún texto que venga del móvil.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from statistics import mean
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from alfred.gateway.formatting import WEEKDAYS_SHORT, spanish_number
from alfred.health.store import HealthRecord, load_records

# SleepSessionRecord.STAGE_TYPE_*: 0 desconocido, 1 despierto, 2 dormido, 3 fuera de la cama,
# 4 ligero, 5 profundo, 6 REM y 7 despierto en la cama
SLEEP_PHASES = {4: "ligero", 5: "profundo", 6: "REM"}
AWAKE_STAGES = frozenset({1, 3, 7})
PHASE_ORDER = ("profundo", "REM", "ligero", "despierto")

# ExerciseSessionRecord.EXERCISE_TYPE_* (valores de la referencia oficial de Health Connect)
EXERCISE_LABELS: Dict[int, str] = {
    0: "otro entreno",
    2: "bádminton",
    4: "béisbol",
    5: "baloncesto",
    8: "bicicleta",
    9: "bicicleta estática",
    10: "bootcamp",
    11: "boxeo",
    13: "calistenia",
    14: "críquet",
    16: "baile",
    25: "elíptica",
    26: "clase dirigida",
    27: "esgrima",
    28: "fútbol americano",
    29: "fútbol australiano",
    31: "frisbee",
    32: "golf",
    33: "respiración guiada",
    34: "gimnasia",
    35: "balonmano",
    36: "HIIT",
    37: "senderismo",
    38: "hockey sobre hielo",
    39: "patinaje sobre hielo",
    44: "artes marciales",
    46: "piragüismo",
    47: "parapente",
    48: "pilates",
    50: "ráquetbol",
    51: "escalada",
    52: "hockey sobre patines",
    53: "remo",
    54: "máquina de remo",
    55: "rugby",
    56: "carrera",
    57: "cinta de correr",
    58: "vela",
    59: "submarinismo",
    60: "patinaje",
    61: "esquí",
    62: "snowboard",
    63: "raquetas de nieve",
    64: "fútbol",
    65: "sóftbol",
    66: "squash",
    68: "subir escaleras",
    69: "máquina de escaleras",
    70: "fuerza",
    71: "estiramientos",
    72: "surf",
    73: "natación en aguas abiertas",
    74: "natación en piscina",
    75: "tenis de mesa",
    76: "tenis",
    78: "voleibol",
    79: "caminar",
    80: "waterpolo",
    81: "pesas",
    82: "silla de ruedas",
    83: "yoga",
}

BASELINE_DAYS = 7
NIGHT_MIN = timedelta(hours=3)  # Una sesión de sueño más corta es una siesta
# Zepp a veces escribe la misma siesta dos veces, solapada o justo una hora después
DUPLICATE_SHIFT = timedelta(hours=1)
DUPLICATE_TOLERANCE = timedelta(minutes=1)


@dataclass
class Sleep:
    start: datetime
    end: datetime
    asleep: timedelta
    phases: Dict[str, timedelta]  # ligero, profundo, REM y despierto


@dataclass
class DayMetrics:
    night: Optional[Sleep] = None  # La sesión de 3 h o más, la más larga, que termina ese día
    naps: List[Sleep] = field(default_factory=list)  # Las más cortas: siestas
    resting_hr: Optional[float] = None
    hrv: Optional[float] = None  # Media durante la noche (o del día, si no hay noche)
    steps: Optional[int] = None
    active_kcal: Optional[float] = None
    exercise: List[Tuple[int, timedelta]] = field(default_factory=list)


def _sleep(record: HealthRecord) -> Optional[Sleep]:
    if record.start is None or record.end is None:
        return None
    phases: Dict[str, timedelta] = defaultdict(timedelta)
    asleep = timedelta()
    stages = record.data.get("stages") or []
    for code, start, end in stages:
        length = datetime.fromisoformat(end) - datetime.fromisoformat(start)
        if code in AWAKE_STAGES:
            phases["despierto"] += length
            continue
        asleep += length
        if code in SLEEP_PHASES:
            phases[SLEEP_PHASES[code]] += length
    if not stages:
        asleep = record.end - record.start
    return Sleep(record.start, record.end, asleep, dict(phases))


def _unique(sessions: Iterable[Sleep]) -> List[Sleep]:
    kept: List[Sleep] = []
    for session in sorted(sessions, key=lambda s: s.start):
        length = session.end - session.start
        repeated = any(
            session.start < other.end
            or (
                abs(length - (other.end - other.start)) <= DUPLICATE_TOLERANCE
                and abs(session.start - other.start - DUPLICATE_SHIFT) <= DUPLICATE_TOLERANCE
            )
            for other in kept
        )
        if not repeated:
            kept.append(session)
    return kept


def _metrics_by_day(records: Sequence[HealthRecord]) -> Dict[date, DayMetrics]:
    grouped: Dict[date, List[HealthRecord]] = defaultdict(list)
    for record in records:
        grouped[record.day].append(record)
    # La HRV de una noche empieza la víspera: se busca entre todas las muestras
    hrv_samples = [
        (r.start, float(r.data["rmssd_ms"])) for r in records if r.type == "hrv" and r.start
    ]

    result: Dict[date, DayMetrics] = {}
    for day, items in grouped.items():
        metrics = DayMetrics()
        sessions = _unique(s for s in (_sleep(r) for r in items if r.type == "sleep") if s)
        nights = [s for s in sessions if s.end - s.start >= NIGHT_MIN]
        if nights:
            metrics.night = max(nights, key=lambda n: n.asleep)
        metrics.naps = [s for s in sessions if s.end - s.start < NIGHT_MIN]
        resting = [float(r.data["bpm"]) for r in items if r.type == "resting_hr"]
        if resting:
            metrics.resting_hr = mean(resting)
        night = metrics.night
        in_night = [v for t, v in hrv_samples if night and night.start <= t <= night.end]
        same_day = [float(r.data["rmssd_ms"]) for r in items if r.type == "hrv"]
        if in_night or same_day:
            metrics.hrv = mean(in_night or same_day)
        for record in items:
            if record.type == "day":
                metrics.steps = record.data.get("steps")
                metrics.active_kcal = record.data.get("active_kcal")
            elif record.type == "exercise" and record.start and record.end:
                metrics.exercise.append(
                    (int(record.data.get("type", 0)), record.end - record.start)
                )
        result[day] = metrics
    return result


def _avg(values: Iterable[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    return mean(present) if present else None


def _duration(value: timedelta) -> str:
    hours, minutes = divmod(round(value.total_seconds() / 60), 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _exercise_list(sessions: Sequence[Tuple[int, timedelta]]) -> str:
    return ", ".join(
        f"{EXERCISE_LABELS.get(kind, 'otro entreno')} {_duration(length)}"
        for kind, length in sessions
    )


def _naps_total(naps: Sequence[Sleep]) -> timedelta:
    return sum((nap.asleep for nap in naps), timedelta())


def _sleep_seconds(metrics: Optional[DayMetrics]) -> Optional[float]:
    return metrics.night.asleep.total_seconds() if metrics and metrics.night else None


def _with_unit(value: float, unit: str) -> str:
    return f"{spanish_number(value)} {unit}"


def _metric(metrics: Optional[DayMetrics], attr: str) -> Optional[float]:
    value = getattr(metrics, attr, None)
    return float(value) if value is not None else None


def _phase_seconds(metrics: Optional[DayMetrics], phase: str) -> Optional[float]:
    if not metrics or not metrics.night or phase not in metrics.night.phases:
        return None
    return metrics.night.phases[phase].total_seconds()


async def night_summary(db_path: Path, today: date, tz: ZoneInfo) -> Optional[str]:
    """Sueño de anoche, pulso en reposo y HRV frente a los 7 días anteriores, y actividad de ayer.

    La línea del sueño solo sale si el reloj registró alguna noche en esos 7 días: quien no duerme
    con él solo tiene siestas, que van con la actividad de ayer.

    None si no hay ningún dato reciente.
    """
    first = today - timedelta(days=BASELINE_DAYS + 1)
    days = _metrics_by_day(await load_records(db_path, first, today))

    def baseline(
        getter: Callable[[Optional[DayMetrics]], Optional[float]], before: date
    ) -> Optional[float]:
        return _avg(
            getter(days.get(before - timedelta(days=i))) for i in range(1, BASELINE_DAYS + 1)
        )

    def latest(attr: str) -> Optional[Tuple[date, float]]:
        # El dato de hoy puede no existir aún a primera hora: vale el de ayer
        for day in (today, today - timedelta(days=1)):
            value = getattr(days.get(day), attr, None)
            if value is not None:
                return day, float(value)
        return None

    def versus(value: float, reference: Optional[float], unit: str) -> str:
        text = f"{spanish_number(value)} {unit}"
        return text + (
            f" (media de los 7 días anteriores: {spanish_number(reference)})" if reference else ""
        )

    lines: List[str] = []
    for attr, label, unit in (
        ("resting_hr", "Pulso en reposo", "lpm"),
        ("hrv", "HRV nocturna", "ms"),
    ):
        found = latest(attr)
        if found:
            day, value = found
            suffix = "" if day == today else " (dato de ayer)"
            reference = baseline(partial(_metric, attr=attr), day)
            lines.append(f"{label}{suffix}: {versus(value, reference, unit)}.")

    yesterday = days.get(today - timedelta(days=1))
    if yesterday:
        segments = []
        if yesterday.steps is not None:
            segments.append(f"{spanish_number(yesterday.steps)} pasos")
        if len(yesterday.naps) == 1:
            segments.append(f"siesta de {_duration(yesterday.naps[0].asleep)}")
        elif yesterday.naps:
            total = _duration(_naps_total(yesterday.naps))
            segments.append(f"{len(yesterday.naps)} siestas ({total} en total)")
        # Zepp solo escribe calorías activas durante los entrenos: son las de los entrenos, no las del día
        kcal = (
            f"{spanish_number(yesterday.active_kcal)} kcal"
            if yesterday.active_kcal is not None
            else None
        )
        if yesterday.exercise:
            exercise = _exercise_list(yesterday.exercise)
            segments.append(f"entrenos: {exercise} ({kcal})" if kcal else f"entrenos: {exercise}")
        elif kcal:
            segments.append(f"{kcal} en entrenos")
        if segments:
            lines.append(f"Ayer: {'; '.join(segments)}.")

    night = days[today].night if today in days else None
    recent_nights = baseline(_sleep_seconds, today)
    if night:
        sleep = (
            f"Sueño de anoche: {_duration(night.asleep)} dormido, "
            f"de {night.start.astimezone(tz):%H:%M} a {night.end.astimezone(tz):%H:%M}"
        )
        phases = ", ".join(
            f"{phase} {_duration(night.phases[phase])}"
            for phase in PHASE_ORDER
            if phase in night.phases
        )
        if phases:
            sleep += f" ({phases})"
        if recent_nights:
            sleep += (
                f". Media de los 7 días anteriores: {_duration(timedelta(seconds=recent_nights))}"
            )
        lines.insert(0, sleep + ".")
    elif lines and recent_nights is not None:
        lines.insert(
            0, "Sueño de anoche: todavía sin datos (el reloj o la app aún no han sincronizado)."
        )
    return "\n".join(lines) or None


async def week_summary(
    db_path: Path, end_day: date, tz: ZoneInfo, today: Optional[date] = None
) -> Optional[str]:
    """Los 7 días que terminan en end_day frente a los 7 anteriores, con el detalle por día.

    Los pasos del día en curso (`today`, por defecto hoy) no entran en la media: el día no ha
    terminado y la bajaría.

    None si esa semana no tiene datos.
    """
    today = today or datetime.now(tz).date()
    start = end_day - timedelta(days=6)
    previous_start = start - timedelta(days=7)
    # Un día más atrás: la HRV de la primera noche empieza la víspera
    days = _metrics_by_day(await load_records(db_path, previous_start - timedelta(days=1), end_day))
    week = [start + timedelta(days=i) for i in range(7)]
    previous = [previous_start + timedelta(days=i) for i in range(7)]
    if not any(day in days for day in week):
        return None

    def average(
        dates: Sequence[date], getter: Callable[[Optional[DayMetrics]], Optional[float]]
    ) -> Optional[float]:
        return _avg(getter(days.get(day)) for day in dates)

    def compare(now: float, before: Optional[float], fmt: Callable[[float], str], what: str) -> str:
        text = f"{fmt(now)} {what}"
        return text + (f" (anterior: {fmt(before)})" if before is not None else "")

    def as_duration(seconds: float) -> str:
        return _duration(timedelta(seconds=seconds))

    lines = [f"Semana del {start:%d/%m} al {end_day:%d/%m}, frente a los 7 días anteriores:"]

    sleep_now = average(week, _sleep_seconds)
    if sleep_now is not None:
        nights = sum(1 for day in week if _sleep_seconds(days.get(day)) is not None)
        line = (
            "- Sueño: "
            + compare(
                sleep_now, average(previous, _sleep_seconds), as_duration, "de media por noche"
            )
            + f", {nights} noches con datos"
        )
        phases = []
        for phase in ("profundo", "REM"):
            value = average(week, partial(_phase_seconds, phase=phase))
            if value is not None:
                phases.append(f"{phase} {as_duration(value)}")
        lines.append(line + (f"; de media, {' y '.join(phases)}." if phases else "."))

    def nap_stats(dates: Sequence[date]) -> Tuple[int, Optional[float]]:
        lengths = [n.asleep.total_seconds() for d in dates if d in days for n in days[d].naps]
        return len(lengths), (mean(lengths) if lengths else None)

    naps, nap_avg = nap_stats(week)
    if naps and nap_avg is not None:
        line = f"- Siestas: {naps}, de {as_duration(nap_avg)} de media"
        previous_naps, previous_avg = nap_stats(previous)
        if previous_naps and previous_avg is not None:
            line += f" (anterior: {previous_naps}, de {as_duration(previous_avg)})"
        lines.append(line + ".")

    finished = [day for day in week if day < today]
    for attr, label, unit, what in (
        ("resting_hr", "Pulso en reposo", "lpm", "de media"),
        ("hrv", "HRV nocturna", "ms", "de media"),
        ("steps", "Pasos", "pasos", "al día de media"),
    ):
        getter = partial(_metric, attr=attr)
        now = average(finished if attr == "steps" else week, getter)
        if now is not None:
            fmt = partial(_with_unit, unit=unit)
            lines.append(f"- {label}: {compare(now, average(previous, getter), fmt, what)}.")

    totals: Dict[int, List[timedelta]] = defaultdict(list)
    for day in week:
        for kind, length in days[day].exercise if day in days else []:
            totals[kind].append(length)
    if totals:
        sessions = ", ".join(
            f"{EXERCISE_LABELS.get(kind, 'otro entreno')} ×{len(lengths)} "
            f"({_duration(sum(lengths, timedelta()))})"
            for kind, lengths in sorted(totals.items(), key=lambda item: -len(item[1]))
        )
        lines.append(f"- Entrenos registrados por el reloj: {sessions}.")
    else:
        lines.append("- Entrenos registrados por el reloj: ninguno.")

    per_day = []
    for day in week:
        metrics = days.get(day)
        if not metrics:
            continue
        parts = []
        if metrics.night:
            parts.append(f"sueño {_duration(metrics.night.asleep)}")
        if metrics.naps:
            label = "siesta" if len(metrics.naps) == 1 else "siestas"
            parts.append(f"{label} {_duration(_naps_total(metrics.naps))}")
        if metrics.resting_hr is not None:
            parts.append(f"{spanish_number(metrics.resting_hr)} lpm")
        if metrics.hrv is not None:
            parts.append(f"HRV {spanish_number(metrics.hrv)} ms")
        if metrics.steps is not None:
            so_far = " hasta ahora" if day >= today else ""
            parts.append(f"{spanish_number(metrics.steps)} pasos{so_far}")
        if parts:
            per_day.append(f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d/%m}: {', '.join(parts)}")
    if per_day:
        lines.append("- Por día: " + "; ".join(per_day) + ".")
    return "\n".join(lines)
