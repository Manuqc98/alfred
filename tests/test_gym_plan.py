"""Tests del plan semanal de gimnasio: validación en código, lo que se crea y los datos (ADR-022)."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from alfred.gym.data import (
    calendar_text,
    catalog_text,
    extract_section,
    history_text,
    items,
    parse_catalog,
    parse_events,
    parse_history,
)
from alfred.gym.plan import (
    CalendarEvent,
    PlanError,
    PlanningContext,
    next_monday,
    parse_plan,
    plan_message,
    plan_note,
    routine_payload,
    sets_text,
    validate_plan,
    week_monday,
)

TZ = ZoneInfo("Europe/Madrid")
MONDAY = date(2026, 11, 23)

CATALOG = parse_catalog(
    {
        "count": 9,
        "exercises": [
            {"id": "SQ", "title": "Squat (Barbell)", "es_title": "Sentadilla (Barra)",
             "muscle_group": "quadriceps", "exercise_type": "weight_reps", "equipment": "barbell"},
            {"id": "LE", "title": "Leg Extension (Machine)", "es_title": "Extensión de piernas",
             "muscle_group": "quadriceps", "exercise_type": "weight_reps", "equipment": "machine"},
            {"id": "RDL", "title": "Romanian Deadlift (Barbell)", "es_title": "Peso muerto rumano",
             "muscle_group": "hamstrings", "exercise_type": "weight_reps", "equipment": "barbell"},
            {"id": "CALF", "title": "Calf Raise (Machine)", "es_title": "Elevación de gemelos",
             "muscle_group": "calves", "exercise_type": "weight_reps", "equipment": "machine"},
            {"id": "BP", "title": "Bench Press (Barbell)", "es_title": "Press de banca (Barra)",
             "muscle_group": "chest", "exercise_type": "weight_reps", "equipment": "barbell"},
            {"id": "CP", "title": "Chest Press Unilateral Gym80", "es_title": "Chest Press Unilateral Gym80",
             "muscle_group": "chest", "exercise_type": "weight_reps", "equipment": "machine",
             "is_custom": True},
            {"id": "LP", "title": "Lat Pulldown (Cable)", "es_title": "Jalón al pecho",
             "muscle_group": "lats", "exercise_type": "weight_reps", "equipment": "machine"},
            {"id": "BIKE", "title": "Cycling", "es_title": "Ciclismo",
             "muscle_group": "cardio", "exercise_type": "duration", "equipment": "none"},
            {"id": "PLANK", "title": "Plank", "es_title": "Plancha",
             "muscle_group": "abdominals", "exercise_type": "duration", "equipment": "none"},
        ],
    }
)  # fmt: skip


def _rows(day: str, title: str, exercises):
    rows = []
    for name, weight, reps, count in exercises:
        for _ in range(count):
            rows.append(
                {
                    "workout_date": day,
                    "start_time": f"{day}T19:00:00",
                    "workout_title": title,
                    "duration_minutes": 80,
                    "exercise_title": name,
                    "set_type": "normal",
                    "weight_kg": weight,
                    "reps": reps,
                }
            )
    return rows


HISTORY_ROWS = _rows(
    "2026-11-16",
    "Pierna y potencia",
    [
        ("Squat (Barbell)", 87.5, 5, 5),
        ("Leg Extension (Machine)", 25, 12, 5),
        ("Romanian Deadlift (Barbell)", 80, 8, 5),
        ("Calf Raise (Machine)", 40, 12, 5),
    ],
) + _rows(
    "2026-11-17",
    "Tren superior",
    [
        ("Bench Press (Barbell)", 65, 6, 5),
        ("Lat Pulldown (Cable)", 50, 10, 5),
        ("Chest Press Unilateral Gym80", 37.5, 10, 5),
        ("Plank", None, None, 5),
    ],
)


def _event(event_id, summary, day, start, end):
    return CalendarEvent(
        id=event_id,
        summary=summary,
        start=datetime.combine(day, time.fromisoformat(start), tzinfo=TZ),
        end=datetime.combine(day, time.fromisoformat(end), tzinfo=TZ),
        day=day,
    )


EVENTS = [
    _event("e1", "Entreno vóley", date(2026, 11, 24), "21:00", "22:30"),
    _event("e2", "Revisión Dentista", date(2026, 11, 26), "17:00", "18:00"),
    _event("e3", "Partido vs CV Rival", date(2026, 11, 28), "18:00", "20:00"),
]


def _ctx(**overrides) -> PlanningContext:
    values = dict(
        monday=MONDAY,
        catalog=CATALOG,
        history=parse_history(HISTORY_ROWS),
        events=EVENTS,
        tz=TZ,
        today=date(2026, 11, 20),
        max_routines=4,
        other_routines=0,
    )
    values.update(overrides)
    return PlanningContext(**values)


def _exercise(template_id, weight, reps, count, warmup=False, seconds=None):
    sets = [{"indicator": "warmup", "weight_kg": 50, "reps": 5}] if warmup else []
    for _ in range(count):
        item = {"indicator": "normal"}
        if weight is not None:
            item["weight_kg"] = weight
        if reps is not None:
            item["reps"] = reps
        if seconds is not None:
            item["duration_seconds"] = seconds
        sets.append(item)
    return {"template_id": template_id, "rest_seconds": 90, "sets": sets}


def _good_plan():
    return {
        "folder_focus": "Fuerza y partido fuera",
        "notes": "Semana normal.",
        "sessions": [
            {
                "date": "2026-11-23",
                "start": "19:00",
                "end": "20:30",
                "title": "Pierna y potencia",
                "focus": "pierna",
                "notes": "Pogo jumps 2x20 tras calentar.",
                "exercises": [
                    _exercise("SQ", 90, 5, 5, warmup=True),
                    _exercise("LE", 25, 12, 5),
                    _exercise("RDL", 82.5, 8, 5),
                    _exercise("CALF", 40, 12, 5),
                ],
            },
            {
                "date": "2026-11-24",
                "start": "17:15",
                "end": "18:30",
                "title": "Tren superior pre-pista",
                "focus": "torso",
                "exercises": [
                    _exercise("BP", 67.5, 6, 5),
                    _exercise("LP", 50, 10, 5),
                    _exercise("CP", 37.5, 10, 5),
                    _exercise("PLANK", None, None, 5, seconds=60),
                ],
            },
        ],
    }


def test_a_good_plan_passes():
    assert validate_plan(parse_plan(_good_plan()), _ctx()) == []


def test_the_plan_of_20_november_is_rejected():
    """Regresión: pecho en el día de pierna, ejercicio repetido con nota falsa, 4-12 series,
    el jueves pegado al dentista y más rutinas de las que caben en Hevy."""
    plan = {
        "folder_focus": "Fuerza, potencia y partido fuera",
        "sessions": [
            {
                "date": "2026-11-23",
                "start": "19:00",
                "end": "20:30",
                "title": "Fuerza pierna + pliometría ATG",
                "focus": "pierna",
                "exercises": [
                    _exercise("SQ", 87.5, 5, 3, warmup=True),
                    _exercise("CP", 40, 8, 3),
                    _exercise("BP", 22.5, 10, 2),
                ],
            },
            {
                "date": "2026-11-24",
                "start": "17:15",
                "end": "18:30",
                "title": "Tren superior pre-pista",
                "focus": "torso",
                "exercises": [
                    _exercise("BP", 67.5, 6, 3, warmup=True),
                    _exercise("CP", 40, 8, 3),
                    {**_exercise("CP", 0, 10, 2), "notes": "Tracciones y core para voley"},
                ],
            },
            {
                "date": "2026-11-26",
                "start": "15:30",
                "end": "16:45",
                "title": "Bici, isométrico y tracciones",
                "focus": "mixto",
                "exercises": [_exercise("CP", 35, 10, 2), _exercise("LE", 35, 10, 2)],
            },
        ],
    }
    errors = "\n".join(validate_plan(parse_plan(plan), _ctx(other_routines=2)))

    assert "Hevy solo admite 2 rutinas más" in errors
    assert "Lunes 23/11: el foco es pierna pero solo 3 de 8 series" in errors
    assert "Lunes 23/11: 8 series efectivas" in errors
    assert "«Chest Press Unilateral Gym80» aparece dos veces" in errors
    assert "Martes 24/11: «Chest Press Unilateral Gym80», serie 1: necesita `weight_kg`" in errors
    assert "Jueves 26/11: tiene 2 ejercicios" in errors
    assert "Jueves 26/11: 15:30–16:45 choca con «Revisión Dentista»" in errors
    # El press de banca a 22,5 kg está muy por debajo de su mejor serie (65 kg)
    assert "«Press de banca (Barra)» a 22,5 kg" in errors


@pytest.mark.parametrize(
    "change, expected",
    [
        (lambda p: p["sessions"][0]["exercises"][0].update(template_id="NOPE"), "`NOPE` no existe"),
        (lambda p: p["sessions"][0]["exercises"][0]["sets"][1].update(weight_kg=99), "a 99 kg"),
        (lambda p: p["sessions"][0].update(date="2026-11-28"), "es día de partido"),
        (lambda p: p["sessions"][0].update(date="2026-11-27"), "víspera de un partido"),
        (lambda p: p["sessions"][0].update(date="2026-11-30"), "fuera de la semana"),
        (lambda p: p["sessions"][1].update(date="2026-11-23"), "ya hay otra sesión ese día"),
        (lambda p: p["sessions"][0].update(end="19:15"), "dura 15 min"),
        (lambda p: p["sessions"][1]["exercises"][3]["sets"][0].pop("duration_seconds"),
         "necesita `duration_seconds`"),
        (lambda p: p.update(folder_focus=""), "Falta `folder_focus`"),
        (lambda p: p.update(deload=True), "`deload` necesita `deload_reason`"),
    ],
)  # fmt: skip
def test_each_rule(change, expected):
    plan = _good_plan()
    change(plan)
    assert any(expected in e for e in validate_plan(parse_plan(plan), _ctx()))


def test_deload_allows_less_volume_and_past_days_are_rejected():
    plan = _good_plan()
    for exercise in plan["sessions"][0]["exercises"]:
        exercise["sets"] = exercise["sets"][:3]
    assert any("series efectivas" in e for e in validate_plan(parse_plan(plan), _ctx()))
    plan.update(deload=True, deload_reason="HRV baja toda la semana")
    assert validate_plan(parse_plan(plan), _ctx()) == []
    assert any(
        "ya ha pasado" in e
        for e in validate_plan(parse_plan(plan), _ctx(today=MONDAY.replace(day=24)))
    )


def test_own_previous_events_do_not_block_their_slot():
    previous = _event("old", "🏋️ Gimnasio - Pierna", MONDAY, "19:00", "20:30")
    ctx = _ctx(events=EVENTS + [previous])
    assert any(
        "choca con «🏋️ Gimnasio - Pierna»" in e for e in validate_plan(parse_plan(_good_plan()), ctx)
    )
    ctx.ignore_event_ids = {"old"}
    assert validate_plan(parse_plan(_good_plan()), ctx) == []


@pytest.mark.parametrize(
    "data, message",
    [
        ([], "objeto JSON"),
        ({"sessions": []}, "al menos una sesión"),
        ({"sessions": [{"date": "23/11"}]}, "AAAA-MM-DD"),
        ({"sessions": [{"date": "2026-11-23", "focus": "piernas"}]}, "`focus`"),
        (
            {"sessions": [{"date": "2026-11-23", "focus": "pierna", "exercises": [{}]}]},
            "template_id",
        ),
        ({"sessions": [{**_good_plan()["sessions"][0], "start": "7pm"}]}, "HH:MM"),
    ],
)
def test_parse_plan_reports_the_shape_problem(data, message):
    with pytest.raises(PlanError, match=message):
        parse_plan(data)


def test_payload_message_and_note():
    plan = parse_plan(_good_plan())
    payload = routine_payload(plan.sessions[0])
    assert payload[0] == {
        "exercise_template_id": "SQ",
        "rest_seconds": 90,
        "notes": "",
        "sets": [{"indicator": "warmup", "weight_kg": 50.0, "reps": 5}]
        + [{"indicator": "normal", "weight_kg": 90.0, "reps": 5}] * 5,
    }
    assert sets_text(plan.sessions[0].exercises[0]) == "5×5 @ 90 kg (+1 calentamiento)"
    assert sets_text(plan.sessions[1].exercises[3]) == "5 × 60 s"

    created = {
        "folder_id": 7,
        "routines": {"0": "r0", "1": "r1"},
        "events": {"0": "ev0"},
        "errors": [],
    }
    message = plan_message(plan, MONDAY, CATALOG, created)
    assert "<b>Semana 23/11–29/11</b>" in message
    assert "<b>Lunes 23/11 · 19:00–20:30</b> — Pierna y potencia" in message
    assert "• Sentadilla (Barra): 5×5 @ 90 kg (+1 calentamiento)" in message
    assert "Tren superior pre-pista ⚠️ sin evento en Calendar" in message

    note = plan_note(
        plan, MONDAY, CATALOG, created, datetime(2026, 11, 20, 19, 0), "gemini-4-argon"
    )
    assert note.startswith("## Plan de la semana 23/11–29/11 — Fuerza y partido fuera")
    assert "- Rutina de Hevy: `r0`" in note and "- Evento de Calendar: `no creado`" in note
    assert "1. Sentadilla (Barra) (`SQ`) — Descanso 90 s: 5×5 @ 90 kg (+1 calentamiento)" in note
    redone = plan_note(
        plan, MONDAY, CATALOG, created, datetime(2026, 11, 20, 19, 0), "m", redone=True
    )
    assert redone.startswith("## Plan rehecho el 20/11 19:00")


def test_week_helpers():
    friday = date(2026, 11, 20)
    assert next_monday(friday) == MONDAY
    assert next_monday(MONDAY) == date(2026, 11, 30)
    assert week_monday("actual", friday) == date(2026, 11, 16)
    assert week_monday("", friday) == week_monday("siguiente", friday) == MONDAY


def test_history_catalog_and_calendar_text():
    text = history_text(
        HISTORY_ROWS[:6] + [{**HISTORY_ROWS[0], "set_type": "warmup", "weight_kg": 50}]
    )
    assert text.splitlines()[0] == "2026-11-16 (lunes) «Pierna y potencia» — 80 min"
    assert "  - Squat (Barbell): 87,5×5, 87,5×5, 87,5×5, 87,5×5, 87,5×5, 50×5 cal" in text
    listing = catalog_text(CATALOG, {"Squat (Barbell)"})
    assert (
        listing.splitlines()[1]
        == "SQ | Sentadilla (Barra) | Squat (Barbell) | quadriceps | weight_reps | barbell"
    )
    assert (
        "CP | Chest Press Unilateral Gym80 | Chest Press Unilateral Gym80 | chest | weight_reps | machine | personalizado"
        in listing
    )

    events = parse_events(
        {"events": [
            {"id": "a", "summary": "Vóley", "start": "2026-11-24T21:00:00+01:00",
             "end": "2026-11-24T22:30:00+01:00", "location": "Pabellón"},
            {"id": "b", "summary": "Viaje", "start": "2026-11-28", "end": "2026-11-29"},
            {"id": "c", "summary": "Roto", "start": "mañana"},
        ]},
        TZ,
    )  # fmt: skip
    assert [e.id for e in events] == ["a", "b"] and events[1].start is None
    assert calendar_text(events) == (
        "- mar 24/11 21:00–22:30 · Vóley · Pabellón\n- sáb 28/11 todo el día · Viaje"
    )
    assert items({"rows": [{"a": 1}, "x"]}, "rows") == [{"a": 1}] and items("nada", "rows") == []


def test_extract_section():
    text = "# Guía\n## 8. Preferencias\nlunes y jueves\n### Detalle\nsí\n## 9. Principios\nRIR 2\n# Otra"
    assert (
        extract_section(text, "8. preferencias")
        == "## 8. Preferencias\nlunes y jueves\n### Detalle\nsí"
    )
    assert extract_section(text, "9.") == "## 9. Principios\nRIR 2"
    assert extract_section(text, "no existe") == ""


def test_parse_plan_strips_duplicate_day_prefixes_and_formats_warmup_only_exercises():
    """Regresión: evita «Lunes 30/11 — Lunes 30/11» y «Bicicleta de Aire:  (+1 calentamiento)»."""
    from alfred.gym.plan import PlanExercise, PlanSet, routine_title

    raw = _good_plan()
    raw["sessions"][0]["title"] = "Lunes 23/11 — Lunes 23/11 — Pierna y potencia"
    plan = parse_plan(raw)

    assert plan.sessions[0].title == "Pierna y potencia"
    assert routine_title(plan.sessions[0]) == "Lunes 23/11 — Pierna y potencia"

    bike_warmup = PlanExercise(
        template_id="BIKE",
        sets=[PlanSet(indicator="warmup", duration_seconds=240)],
    )
    assert sets_text(bike_warmup) == "240 s (calentamiento)"


def test_weight_duration_enforces_load_range():
    """Los ejercicios `weight_duration` (p. ej. isométrico con carga) también validan el salto de peso."""
    iso_catalog = {
        **CATALOG,
        "ISO": parse_catalog(
            {
                "exercises": [
                    {
                        "id": "ISO",
                        "title": "Isometric Quad",
                        "es_title": "Cuádriceps isométrico",
                        "muscle_group": "quadriceps",
                        "exercise_type": "weight_duration",
                        "equipment": "machine",
                    }
                ]
            }
        )["ISO"],
    }
    iso_history = HISTORY_ROWS + [
        {
            "workout_date": "2026-11-16",
            "start_time": "2026-11-16T19:00:00",
            "workout_title": "Pierna",
            "exercise_title": "Isometric Quad",
            "set_type": "normal",
            "weight_kg": 20.0,
            "reps": None,
        }
    ]
    raw = _good_plan()
    raw["sessions"][0]["exercises"][1] = _exercise("ISO", 35, None, 4, seconds=45)
    errors = validate_plan(
        parse_plan(raw), _ctx(catalog=iso_catalog, history=parse_history(iso_history))
    )
    assert any("«Cuádriceps isométrico» a 35 kg" in e for e in errors)
