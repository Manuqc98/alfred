"""Tests del planificador de gimnasio: corrección, creación en código y «Rehacer» (ADR-022)."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.config import Settings
from alfred.gym.planner import REDO_PREFIX, STATE_PREFIX, GymPlanner
from alfred.llm.base import LLMProvider
from alfred.llm.types import LLMResponse
from alfred.memory.db import get_state, init_db
from alfred.security.permissions import PermissionLevel
from alfred.vault.capture import VaultWriter

TZ = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 11, 20, 19, 0, tzinfo=TZ)

CATALOG = {
    "exercises": [
        {"id": "SQ", "title": "Squat (Barbell)", "es_title": "Sentadilla (Barra)",
         "muscle_group": "quadriceps", "exercise_type": "weight_reps"},
        {"id": "LE", "title": "Leg Extension (Machine)", "es_title": "Extensión de piernas",
         "muscle_group": "quadriceps", "exercise_type": "weight_reps"},
        {"id": "RDL", "title": "Romanian Deadlift (Barbell)", "es_title": "Peso muerto rumano",
         "muscle_group": "hamstrings", "exercise_type": "weight_reps"},
        {"id": "BP", "title": "Bench Press (Barbell)", "es_title": "Press de banca (Barra)",
         "muscle_group": "chest", "exercise_type": "weight_reps"},
    ]
}  # fmt: skip
HISTORY = [
    {
        "workout_date": "2026-11-16",
        "start_time": "2026-11-16T19:00:00",
        "workout_title": "Pierna",
        "exercise_title": title,
        "set_type": "normal",
        "weight_kg": weight,
        "reps": 5,
    }
    for title, weight in (
        ("Squat (Barbell)", 85),
        ("Leg Extension (Machine)", 25),
        ("Romanian Deadlift (Barbell)", 80),
    )
    for _ in range(4)
]


def _session(weight=87.5, bench_sets=0):
    exercises = [
        {"template_id": "SQ", "rest_seconds": 120, "sets": [{"weight_kg": weight, "reps": 5}] * 4},
        {"template_id": "LE", "rest_seconds": 90, "sets": [{"weight_kg": 25, "reps": 5}] * 4},
        {"template_id": "RDL", "rest_seconds": 120, "sets": [{"weight_kg": 80, "reps": 5}] * 4},
    ]
    if bench_sets:
        exercises.append({"template_id": "BP", "sets": [{"weight_kg": 60, "reps": 5}] * bench_sets})
    return {
        "date": "2026-11-23",
        "start": "19:00",
        "end": "20:30",
        "title": "Pierna",
        "focus": "pierna",
        "exercises": exercises,
    }


def _plan(**kwargs):
    return json.dumps({"folder_focus": "Fuerza", "sessions": [_session(**kwargs)]})


class FakeHevyAndCalendar:
    """MCP falso con estado: lo que se crea aparece en los listados y se puede borrar."""

    def __init__(self, other_routines=1, catalog=CATALOG):
        self.calls = []
        self.catalog = catalog
        self.folders = [{"id": 9, "title": "Fijas"}]
        self.routines = [
            {"id": f"fixed{i}", "title": "Estiramientos", "folder_id": 9, "exercises": []}
            for i in range(other_routines)
        ]
        self.events = [
            {"id": "voley", "summary": "Entreno vóley", "start": "2026-11-24T21:00:00+01:00",
             "end": "2026-11-24T22:30:00+01:00"}
        ]  # fmt: skip
        self._next = 0

    def _id(self, prefix):
        self._next += 1
        return f"{prefix}{self._next}"

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        ok = {"status": "success"}
        if name == "hevy_exercise_catalog":
            if self.catalog is None:
                raise RuntimeError("sin catálogo")
            return json.dumps(self.catalog)
        if name == "hevy_query_sql":
            return json.dumps({"row_count": len(HISTORY), "rows": HISTORY})
        if name == "hevy_get_folders":
            return json.dumps({"routine_folders": self.folders})
        if name == "hevy_list_routines":
            return json.dumps(self.routines)
        if name == "gcal_list_events":
            return json.dumps({"events": self.events})
        if name == "hevy_create_folder":
            folder = {"id": 100 + len(self.calls), "title": arguments["title"]}
            self.folders.append(folder)
            return json.dumps({**ok, "data": folder})
        if name == "hevy_create_routine":
            routine_id = self._id("r")
            self.routines.append({"id": routine_id, "folder_id": arguments.get("folder_id")})
            return json.dumps({**ok, "data": {"routineId": routine_id}})
        if name == "gcal_create_event":
            event_id = self._id("ev")
            self.events.append({"id": event_id, "summary": arguments["summary"],
                                "start": arguments["start_time"], "end": arguments["end_time"]})  # fmt: skip
            return json.dumps({**ok, "event": {"id": event_id}})
        if name == "hevy_delete_routine":
            self.routines = [r for r in self.routines if r["id"] != arguments["routine_id"]]
            return json.dumps(ok)
        if name == "hevy_delete_folder":
            self.folders = [f for f in self.folders if f["id"] != arguments["folder_id"]]
            return json.dumps(ok)
        if name == "gcal_delete_event":
            self.events = [e for e in self.events if e["id"] != arguments["event_id"]]
            return json.dumps(ok)
        return "{}"

    def names(self):
        return [name for name, _ in self.calls]


class Scripted(LLMProvider):
    def __init__(self, *contents):
        self.contents = list(contents)
        self.calls = []

    @property
    def provider_name(self):
        return "scripted"

    @property
    def model_name(self):
        return "gemini-4-argon"

    async def generate(self, messages, tools=None, options=None):
        self.calls.append({"messages": list(messages), "options": options})
        return LLMResponse(content=self.contents.pop(0))


@pytest.fixture
async def setup(tmp_path):
    db = tmp_path / "t.db"
    await init_db(db)
    vault = tmp_path / "vault"
    (vault / "Gym").mkdir(parents=True)
    (vault / "Notas.md").write_text(
        "# Guía\n## Principios\nRIR 2\n## Otra\nnada\n", encoding="utf-8"
    )
    (vault / "Gym/Planificacion_Semana_2026-11-16_a_2026-11-22.md").write_text(
        "plan anterior", encoding="utf-8"
    )
    settings = Settings(
        telegram_bot_token="t",
        telegram_allowed_user_id=1,
        database_path=db,
        vault_path=vault,
        gym_plan_dir="Gym",
        gym_planner_notes="Notas.md#Principios",
        gym_event_location="Gimnasio",
    )
    orchestrator = MagicMock()
    orchestrator.db_path = db
    orchestrator.long_term_memory = None
    orchestrator.permission_gate.get_level.return_value = PermissionLevel.AUTO
    orchestrator.external_block = lambda source, text: f"[{source}]\n{text}"
    orchestrator.redact = lambda text: text
    orchestrator.track_usage = AsyncMock()
    orchestrator.record_proactive_message = AsyncMock()
    writer = VaultWriter(vault, routes={}, plan_dir="Gym")

    def build(mcp, provider):
        return GymPlanner(settings, orchestrator, mcp, provider, writer, now=lambda: NOW)

    return build, orchestrator, vault, db


async def test_invalid_plan_is_corrected_then_created_in_order(setup):
    build, orchestrator, vault, db = setup
    mcp = FakeHevyAndCalendar()
    # El primero mete press de banca en el día de pierna: no pasa la validación
    provider = Scripted(_plan(bench_sets=10), _plan())
    planner = build(mcp, provider)

    result = await planner.plan_week(datetime(2026, 11, 23).date())

    assert result.ok, result.text
    assert len(provider.calls) == 2
    options = provider.calls[0]["options"]
    assert options.response_mime_type == "application/json" and options.thinking_level == "high"
    prompt = provider.calls[0]["messages"][0].content
    assert "RIR 2" in prompt and "plan anterior" in prompt and "SQ | Sentadilla (Barra)" in prompt
    assert "Squat (Barbell): 85×5" in prompt and "Entreno vóley" in prompt
    correction = provider.calls[1]["messages"][-1].content
    assert "el foco es pierna pero solo 12 de 22 series" in correction
    assert orchestrator.track_usage.await_count == 2

    created = [
        n for n in mcp.names() if n.endswith(("create_folder", "create_routine", "create_event"))
    ]
    assert created == ["hevy_create_folder", "hevy_create_routine", "gcal_create_event"]
    routine_args = dict(mcp.calls)["hevy_create_routine"]
    assert routine_args["title"] == "Lunes 23/11 — Pierna" and routine_args["folder_id"] > 100
    assert json.loads(routine_args["exercises_json"])[0]["exercise_template_id"] == "SQ"
    event_args = dict(mcp.calls)["gcal_create_event"]
    assert event_args["color_id"] == "1" and event_args["location"] == "Gimnasio"
    assert event_args["start_time"] == "2026-11-23T19:00:00+01:00"

    state = json.loads(await get_state(db, STATE_PREFIX + "2026-11-23") or "{}")
    assert state["routines"] == {"0": "r1"} and state["events"] == {"0": "ev2"}
    note = (vault / "Gym/Planificacion_Semana_2026-11-23_a_2026-11-29.md").read_text(
        encoding="utf-8"
    )
    assert note.startswith('---\ntitle: "Planificación de la semana 23/11–29/11"')
    assert "## Plan de la semana 23/11–29/11 — Fuerza" in note and "`r1`" in note
    assert "<b>Lunes 23/11 · 19:00–20:30</b> — Pierna" in result.text


async def test_plan_that_stays_invalid_creates_nothing(setup):
    build, _, vault, _ = setup
    mcp = FakeHevyAndCalendar()
    planner = build(mcp, Scripted(_plan(bench_sets=8), "esto no es JSON"))

    result = await planner.plan_week(datetime(2026, 11, 23).date())

    assert not result.ok
    assert "no ha pasado las comprobaciones" in result.text
    assert "La respuesta no es un JSON válido." in result.text
    assert not [n for n in mcp.names() if "create" in n or "delete" in n]
    assert not (vault / "Gym/Planificacion_Semana_2026-11-23_a_2026-11-29.md").exists()


async def test_redo_replaces_only_its_own_week(setup):
    build, _, vault, db = setup
    mcp = FakeHevyAndCalendar()
    monday = datetime(2026, 11, 23).date()
    await build(mcp, Scripted(_plan())).plan_week(monday)
    mcp.calls.clear()

    # Rehacer: el evento propio no bloquea su hueco y se borra junto a su rutina y carpeta
    result = await build(mcp, Scripted(_plan(weight=90))).plan_week(monday)

    assert result.ok, result.text
    deletes = [
        (n, a)
        for n, a in mcp.calls
        if n.endswith(("delete_event", "delete_routine", "delete_folder"))
    ]
    assert ("gcal_delete_event", {"event_id": "ev2"}) in deletes
    assert ("hevy_delete_routine", {"routine_id": "r1"}) in deletes
    assert [n for n, _ in deletes].count("hevy_delete_folder") == 1
    assert {r["id"] for r in mcp.routines} == {"fixed0", "r3"}  # la rutina «Fijas» sigue
    assert [e["id"] for e in mcp.events] == ["voley", "ev4"]
    state = json.loads(await get_state(db, STATE_PREFIX + "2026-11-23") or "{}")
    assert state["routines"] == {"0": "r3"}
    note = (vault / "Gym/Planificacion_Semana_2026-11-23_a_2026-11-29.md").read_text(
        encoding="utf-8"
    )
    assert note.count("title: ") == 1 and "## Plan rehecho el 20/11 19:00 — Fuerza" in note


async def test_full_hevy_or_missing_catalog_stop_before_the_model(setup):
    build, _, _, _ = setup
    monday = datetime(2026, 11, 23).date()

    provider = Scripted()
    result = await build(FakeHevyAndCalendar(other_routines=4), provider).plan_week(monday)
    assert not result.ok and "Hevy ya tiene 4 rutinas de 4" in result.text
    assert provider.calls == []

    result = await build(FakeHevyAndCalendar(catalog=None), provider).plan_week(monday)
    assert not result.ok and "no responden" in result.text and provider.calls == []


async def test_run_and_deliver_sends_the_plan_with_a_redo_button(setup):
    build, orchestrator, _, _ = setup
    planner = build(FakeHevyAndCalendar(), Scripted(_plan()))
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await planner.run_and_deliver(bot, 1, datetime(2026, 11, 23).date())

    kwargs = bot.send_message.call_args.kwargs
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == f"{REDO_PREFIX}2026-11-23"
    assert "Semana 23/11–29/11" in kwargs["text"]
    orchestrator.record_proactive_message.assert_awaited_once()


async def test_skip_sync_avoids_duplicate_hevy_sync_after_weekly_review(setup):
    build, _, _, _ = setup
    mcp = FakeHevyAndCalendar()
    result = await build(mcp, Scripted(_plan())).plan_week(
        datetime(2026, 11, 23).date(), skip_sync=True
    )

    assert result.ok
    assert "hevy_sync_incremental" not in mcp.names()


def test_default_fallbacks_never_reach_flash_lite():
    settings = Settings(telegram_bot_token="t", telegram_allowed_user_id=1)
    assert settings.gym_planner_model == "gemini-4-argon"
    assert "lite" not in settings.gym_planner_fallback_models


async def test_redo_keeps_ids_that_failed_to_delete_for_the_next_redo(setup):
    build, _, _, db = setup
    mcp = FakeHevyAndCalendar()
    monday = datetime(2026, 11, 23).date()
    await build(mcp, Scripted(_plan())).plan_week(monday)

    original_call = mcp.call_tool

    async def flaky(name, arguments):
        if name == "gcal_delete_event":
            raise RuntimeError("Calendar caído")
        return await original_call(name, arguments)

    mcp.call_tool = flaky  # type: ignore[method-assign]
    result = await build(mcp, Scripted(_plan(weight=90))).plan_week(monday)

    assert result.ok
    assert "No he podido borrar 1 eventos del plan anterior" in result.text
    state = json.loads(await get_state(db, STATE_PREFIX + "2026-11-23") or "{}")
    # El evento antiguo sigue registrado para que el siguiente «Rehacer» lo borre
    assert "ev2" in state["events"].values()


async def test_apply_and_remove_execute_independent_mcp_calls_in_parallel(setup):
    """Crear rutinas/eventos y borrar los anteriores se ejecutan concurrentemente."""
    import asyncio

    build, _, _, _ = setup
    mcp = FakeHevyAndCalendar()
    original_call = mcp.call_tool

    active_create = 0
    max_active_create = 0
    active_delete = 0
    max_active_delete = 0

    async def timed_call(name, arguments):
        nonlocal active_create, max_active_create, active_delete, max_active_delete
        if name in ("hevy_create_routine", "gcal_create_event"):
            active_create += 1
            max_active_create = max(max_active_create, active_create)
            await asyncio.sleep(0.03)
            res = await original_call(name, arguments)
            active_create -= 1
            return res
        if name in ("hevy_delete_routine", "gcal_delete_event"):
            active_delete += 1
            max_active_delete = max(max_active_delete, active_delete)
            await asyncio.sleep(0.03)
            res = await original_call(name, arguments)
            active_delete -= 1
            return res
        return await original_call(name, arguments)

    mcp.call_tool = timed_call  # type: ignore[method-assign]
    monday = datetime(2026, 11, 23).date()

    res1 = await build(mcp, Scripted(_plan())).plan_week(monday)
    assert res1.ok
    # La sesión crea rutina + evento en paralelo (2 llamadas simultáneas)
    assert max_active_create >= 2

    res2 = await build(mcp, Scripted(_plan(weight=90))).plan_week(monday)
    assert res2.ok
    # Al rehacer, borra rutina previa + evento previo en paralelo
    assert max_active_delete >= 2
