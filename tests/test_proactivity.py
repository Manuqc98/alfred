"""Tests para el motor de proactividad: tareas persistentes, recordatorios, heartbeat y Hevy."""

import asyncio
import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode

from alfred.config import Settings
from alfred.llm.types import ToolResult
from alfred.memory.db import get_state, init_db, set_state
from alfred.memory.longterm import LongTermMemory
from alfred.memory.schedules import add_job, get_job, list_jobs
from alfred.proactivity.engine import (
    BRIEFING_SOURCES,
    DEFAULT_HEARTBEAT_CHECKLIST,
    HEARTBEAT_SOURCES,
    HEARTBEAT_TOOLS,
    ProactivityEngine,
    checklist_only_email,
    is_quiet_time,
    no_unread_email,
    parse_when,
)
from alfred.proactivity.prompts import (
    HEARTBEAT_EMAIL_JSON_PROMPT,
    HEARTBEAT_PROMPT,
    IMPORTANT_EMAILS,
    MORNING_BRIEFING_PROMPT,
)

TZ = ZoneInfo("Europe/Madrid")


def _tool_res(name: str, payload, *, is_error: bool = False) -> ToolResult:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    wrapped = f'<untrusted_external_content source="{name}">\n{body}\n</untrusted_external_content>'
    return ToolResult(call_id=f"prefetch_{name}", name=name, content=wrapped, is_error=is_error)


def _default_collect_results(calls):
    results = []
    for name, _ in calls:
        if name == "gcal_list_events":
            results.append(_tool_res(name, {"count": 0, "events": []}))
        elif name == "gtasks_list_tasks":
            results.append(_tool_res(name, {"status": "success", "count": 0, "tasks": []}))
        elif name == "gmail_list_unread":
            results.append(_tool_res(name, {"query": "is:unread", "count": 0, "messages": []}))
        elif name == "tradeando_today":
            results.append(_tool_res(name, {"closed_trades": 0, "pnl_cash_net": 0.0, "events": []}))
        elif name == "hevy_query_sql":
            results.append(_tool_res(name, {"row_count": 0, "rows": []}))
        else:
            results.append(_tool_res(name, {}))
    return results


@pytest.fixture
async def settings(tmp_path):
    db_file = tmp_path / "proactivity.db"
    await init_db(db_file)
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123456789,
        database_path=db_file,
        heartbeat_start_hour=0,
        heartbeat_end_hour=24,
        quiet_hours_start="03:00",
        quiet_hours_end="03:01",
    )


@pytest.fixture
def mock_app():
    app = MagicMock()
    app.bot = MagicMock()
    app.bot.send_message = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps({"correos_importantes": [], "enfoque": "Buen día."})
    )
    orchestrator.record_proactive_message = AsyncMock()
    orchestrator.collect_tool_context = AsyncMock(return_value="Reunión con el banco a las 10:00")
    orchestrator.collect_tool_results = AsyncMock(side_effect=_default_collect_results)
    orchestrator.external_block = MagicMock(side_effect=lambda source, text: f"[{source}] {text}")
    orchestrator.redact = MagicMock(side_effect=lambda text: text)
    app.bot_data = {
        "allowed_user_id": 123456789,
        "alfred_tone": "jarvis",
        "is_sleeping": False,
        "orchestrator": orchestrator,
    }
    return app


def test_parse_when_formats():
    kind, spec = parse_when("2030-01-02T09:30:00", TZ)
    assert kind == "once"
    assert datetime.fromisoformat(spec).tzinfo is not None

    assert parse_when("0 9 * * 1", TZ) == ("cron", "0 9 * * 1")

    with pytest.raises(ValueError):
        parse_when("mañana a las 9", TZ)


def test_is_quiet_time_wraps_midnight():
    day = datetime(2026, 11, 3, tzinfo=TZ)
    assert is_quiet_time(day.replace(hour=23, minute=30), "23:00", "07:30")
    assert is_quiet_time(day.replace(hour=6), "23:00", "07:30")
    assert not is_quiet_time(day.replace(hour=12), "23:00", "07:30")
    assert is_quiet_time(day.replace(hour=14), "13:00", "15:00")


@pytest.mark.asyncio
async def test_start_seeds_system_jobs_once(mock_app, settings):
    """Las rutinas de sistema se siembran como filas editables una sola vez."""
    engine = ProactivityEngine(mock_app, settings)
    await engine.start()

    jobs = await list_jobs(settings.database_path)
    keys = {j.system_key for j in jobs}
    assert keys == {"morning_briefing", "weekly_review", "ibkr_weekly", "hevy_weekly"}

    scheduler_ids = {j.id for j in engine.scheduler.get_jobs()}
    assert "heartbeat" in scheduler_ids
    assert "hevy_watcher" not in scheduler_ids  # Sustituido por la revisión de los viernes

    briefing = next(j for j in jobs if j.system_key == "morning_briefing")
    next_run = engine.get_next_run(f"job:{briefing.id}")
    assert next_run is not None and next_run.hour == 8 and next_run.minute == 0

    engine.stop()
    await asyncio.sleep(0)
    assert not engine.scheduler.running

    # Un segundo arranque no duplica las tareas, aunque el usuario haya cancelado alguna
    engine2 = ProactivityEngine(mock_app, settings)
    await engine2.cancel_job(briefing.id)
    await engine2.start()
    assert len(await list_jobs(settings.database_path, enabled_only=False)) == len(jobs)
    assert engine2.get_next_run(f"job:{briefing.id}") is None
    engine2.stop()


@pytest.mark.asyncio
async def test_start_disables_retired_system_jobs(mock_app, settings):
    """Una tarea de sistema que ya no está en SYSTEM_JOBS se desactiva y no se programa."""
    retired = await add_job(
        settings.database_path,
        "Evening Review",
        "cron",
        "30 21 * * *",
        prompt="Resumen del día",
        system_key="evening_review",
    )
    user_job = await add_job(
        settings.database_path, "Regar", "cron", "0 20 * * *", message="Riega las plantas"
    )

    engine = ProactivityEngine(mock_app, settings)
    await engine.start()

    stored = await get_job(settings.database_path, retired.id)
    assert stored is not None and not stored.enabled
    assert engine.get_next_run(f"job:{retired.id}") is None
    assert engine.get_next_run(f"job:{user_job.id}") is not None
    engine.stop()


@pytest.mark.asyncio
async def test_system_job_runs_in_background_and_is_delivered(mock_app, settings):
    orchestrator = mock_app.bot_data["orchestrator"]
    today_iso = datetime.now(TZ).date().isoformat()
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[
            _tool_res(
                "gcal_list_events",
                {
                    "count": 1,
                    "events": [
                        {
                            "summary": "Reunión con el banco",
                            "start": f"{today_iso}T10:00:00+01:00",
                            "end": f"{today_iso}T11:00:00+01:00",
                        }
                    ],
                },
            ),
            _tool_res("gtasks_list_tasks", {"status": "success", "count": 0, "tasks": []}),
            _tool_res(
                "gmail_list_unread",
                {
                    "query": "is:unread",
                    "count": 1,
                    "messages": [
                        {
                            "id": "m1",
                            "thread_id": "t1",
                            "from": "Banco <info@banco.example>",
                            "subject": "Confirmar cita",
                            "date": today_iso,
                            "snippet": "Confirma asistencia",
                        }
                    ],
                },
            ),
        ]
    )
    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps(
            {
                "correos_importantes": [
                    {"id": "m1", "motivo": "Confirmar cita antes de las 10:00"},
                    {"id": "inventado", "motivo": "No existe"},
                ],
                "enfoque": "Prioriza la reunión con el banco a las 10:00.",
            }
        )
    )
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    briefing = next(
        j for j in await list_jobs(settings.database_path) if j.system_key == "morning_briefing"
    )

    text = await engine._run_job(briefing.id)

    assert text is not None
    assert "Reunión con el banco" in text
    assert "**Banco** — *Confirmar cita*: Confirmar cita antes de las 10:00" in text
    assert "No existe" not in text
    assert "Prioriza la reunión con el banco" in text
    orchestrator.collect_tool_results.assert_awaited_once_with(BRIEFING_SOURCES)
    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "[vault_inbox]" in prompt
    assert IMPORTANT_EMAILS in prompt
    kwargs = orchestrator.run_background_task.call_args.kwargs
    assert kwargs["deliver_session_id"] is None
    assert kwargs["title"] == "Morning Briefing"
    assert kwargs["include_tools"] == frozenset()
    assert kwargs["response_mime_type"] == "application/json"
    # En la conversación se guarda el briefing ensamblado en español, nunca el JSON crudo
    orchestrator.record_proactive_message.assert_awaited_once_with(
        "123456789", "Morning Briefing", text
    )
    call_kwargs = mock_app.bot.send_message.call_args.kwargs
    assert call_kwargs["chat_id"] == 123456789
    assert "<b>Agenda del día</b>" in call_kwargs["text"]
    assert call_kwargs["parse_mode"] == ParseMode.HTML


@pytest.mark.asyncio
async def test_system_job_skipped_when_sleeping(mock_app, settings):
    mock_app.bot_data["is_sleeping"] = True
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    briefing = (await list_jobs(settings.database_path))[0]

    assert await engine._run_job(briefing.id) is None
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()
    mock_app.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_silent_background_result_sends_nothing(mock_app, settings):
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(return_value=None)
    engine = ProactivityEngine(mock_app, settings)
    engine.scheduler.start(paused=True)
    job = await engine.create_job("Revisar gastos", "0 18 * * 5", prompt="Revisa mis gastos")

    assert await engine._run_job(job.id) is None
    mock_app.bot.send_message.assert_not_called()
    engine.stop()


@pytest.mark.asyncio
async def test_reminder_once_sends_buttons_and_disables(mock_app, settings):
    """Un recordatorio literal se envía sin LLM, con botones, aunque Alfred hiberne."""
    mock_app.bot_data["is_sleeping"] = True
    engine = ProactivityEngine(mock_app, settings)
    engine.scheduler.start(paused=True)
    when = (datetime.now(TZ) + timedelta(hours=1)).isoformat()
    job = await engine.create_job("Llamar al banco", when, message="Llamar al banco")
    assert engine.get_next_run(f"job:{job.id}") is not None

    await engine._run_job(job.id)

    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()
    kwargs = mock_app.bot.send_message.call_args.kwargs
    assert "Llamar al banco" in kwargs["text"]
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert f"rem_done:{job.id}" in buttons
    assert f"rem_snooze:{job.id}:60" in buttons
    mock_app.bot_data["orchestrator"].record_proactive_message.assert_awaited_once()

    stored = await get_job(settings.database_path, job.id)
    assert stored is not None and stored.enabled is False
    engine.stop()


@pytest.mark.asyncio
async def test_create_job_rejects_past_dates_and_snooze_creates_new_job(mock_app, settings):
    engine = ProactivityEngine(mock_app, settings)
    engine.scheduler.start(paused=True)
    with pytest.raises(ValueError):
        await engine.create_job("Tarde", "2020-01-01T10:00:00")

    when = (datetime.now(TZ) + timedelta(minutes=5)).isoformat()
    job = await engine.create_job("Agua", when)
    assert job.message == "Agua"

    snoozed = await engine.snooze(job.id, 60)
    assert snoozed is not None and snoozed.id != job.id
    next_run = engine.get_next_run(f"job:{snoozed.id}")
    assert next_run is not None
    assert next_run > datetime.now(TZ) + timedelta(minutes=55)

    assert await engine.cancel_job(snoozed.id)
    assert engine.get_next_run(f"job:{snoozed.id}") is None
    engine.stop()


def _gmail_unread_result(*messages) -> ToolResult:
    return _tool_res(
        "gmail_list_unread",
        {
            "query": "is:unread",
            "count": len(messages),
            "estimated_total": len(messages),
            "messages": list(messages),
        },
    )


@pytest.mark.asyncio
async def test_heartbeat_deduplicates_seen_emails_and_validates_ids(mock_app, settings):
    """Deduplicación determinista por ID: evalúa una vez, valida IDs y no repite ni gasta LLM."""
    msg_urgent = {
        "id": "m1",
        "thread_id": "t1",
        "from": '"Seguridad Banco" <seguridad@banco.example>',
        "subject": "Confirmar operación",
        "date": "2026-11-22",
        "snippet": "Requiere confirmación hoy",
    }
    msg_promo = {
        "id": "m2",
        "thread_id": "t2",
        "from": "news@tienda.example",
        "subject": "Ofertas de temporada",
        "date": "2026-11-22",
        "snippet": "Descuentos",
    }
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[_gmail_unread_result(msg_urgent, msg_promo)]
    )
    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps(
            {
                "notificar": [
                    {"id": "m1", "motivo": "Confirmar la operación hoy"},
                    {"id": "alucinado", "motivo": "No existe"},
                ]
            }
        )
    )
    engine = ProactivityEngine(mock_app, settings)

    alert = await engine.run_heartbeat()
    assert alert is not None
    assert "**Seguridad Banco** — *Confirmar operación*: Confirmar la operación hoy" in alert
    assert "No existe" not in alert
    kwargs = orchestrator.run_background_task.call_args.kwargs
    assert kwargs["light"] is True
    assert kwargs["include_tools"] == frozenset()
    assert kwargs["response_mime_type"] == "application/json"
    assert kwargs["deliver_session_id"] is None
    assert IMPORTANT_EMAILS in orchestrator.run_background_task.call_args.args[0]
    orchestrator.collect_tool_results.assert_awaited_once_with(HEARTBEAT_SOURCES)
    orchestrator.record_proactive_message.assert_awaited_once_with("123456789", "Heartbeat", alert)
    mock_app.bot.send_message.assert_awaited_once()
    seen = json.loads(await get_state(settings.database_path, "heartbeat_seen_email_ids") or "[]")
    assert seen == ["m1", "m2"]
    recent = json.loads(await get_state(settings.database_path, "heartbeat_recent") or "[]")
    assert len(recent) == 1 and "Confirmar operación" in recent[0]

    # Segundo latido con los mismos correos sin leer: 0 llamadas al LLM y 0 avisos repetidos
    orchestrator.run_background_task.reset_mock()
    assert await engine.run_heartbeat() is None
    orchestrator.run_background_task.assert_not_called()

    # Una respuesta NUEVA en el mismo hilo (distinto `id`, mismo `thread_id`) sí se evalúa
    msg_reply = {
        "id": "m3",
        "thread_id": "t1",
        "from": '"Seguridad Banco" <seguridad@banco.example>',
        "subject": "Re: Confirmar operación",
        "date": "2026-11-22",
        "snippet": "Último aviso",
    }
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[_gmail_unread_result(msg_urgent, msg_promo, msg_reply)]
    )
    orchestrator.run_background_task = AsyncMock(return_value=json.dumps({"notificar": []}))
    assert await engine.run_heartbeat() is None
    orchestrator.run_background_task.assert_awaited_once()
    prompt_reply = orchestrator.run_background_task.call_args.args[0]
    assert "m3" in prompt_reply and "m2" not in prompt_reply
    seen_after = json.loads(
        await get_state(settings.database_path, "heartbeat_seen_email_ids") or "[]"
    )
    assert "m3" in seen_after


@pytest.mark.asyncio
async def test_heartbeat_invalid_json_or_send_failure_does_not_mark_seen(mock_app, settings):
    """Si el JSON es inválido o falla Telegram, los correos no se marcan vistos y se reintentan."""
    msg = {
        "id": "m9",
        "thread_id": "t9",
        "from": "persona@example.com",
        "subject": "Urgente",
        "date": "2026-11-22",
        "snippet": "Llámame hoy",
    }
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results = AsyncMock(return_value=[_gmail_unread_result(msg)])
    orchestrator.run_background_task = AsyncMock(return_value="respuesta no json")
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    assert await get_state(settings.database_path, "heartbeat_seen_email_ids") is None

    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps({"notificar": [{"id": "m9", "motivo": "Llamar hoy"}]})
    )
    mock_app.bot.send_message = AsyncMock(side_effect=RuntimeError("sin red"))
    assert await engine.run_heartbeat() is None
    assert await get_state(settings.database_path, "heartbeat_seen_email_ids") is None

    mock_app.bot.send_message = AsyncMock()
    sent = await engine.run_heartbeat()
    assert sent is not None and "Urgente" in sent
    assert json.loads(
        await get_state(settings.database_path, "heartbeat_seen_email_ids") or "[]"
    ) == ["m9"]


@pytest.mark.asyncio
async def test_heartbeat_custom_checklist_uses_tools_and_remembers_recent(
    mock_app, settings, tmp_path
):
    """Con una checklist personalizada (no solo correo) conserva herramientas y dedup de correo."""
    vault = tmp_path / "vault"
    (vault / "Alfred").mkdir(parents=True)
    (vault / "Alfred" / "HEARTBEAT.md").write_text(
        "- Correos importantes (gmail_list_unread).\n- Revisa el inbox del vault."
    )
    memory = LongTermMemory(vault, "Alfred")
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.run_background_task = AsyncMock(return_value="Hay una nota urgente en el inbox.")
    engine = ProactivityEngine(mock_app, settings, long_term_memory=memory)

    assert await engine.run_heartbeat() == "Hay una nota urgente en el inbox."
    assert orchestrator.run_background_task.call_args.kwargs["include_tools"] == HEARTBEAT_TOOLS
    recent = json.loads(await get_state(settings.database_path, "heartbeat_recent") or "[]")
    assert len(recent) == 1 and "nota urgente" in recent[0]

    await engine.run_heartbeat()
    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "nota urgente en el inbox" in prompt


def test_heartbeat_leaves_google_calendar_and_tasks_to_google():
    """Google ya avisa de sus eventos y tareas: el heartbeat no los consulta ni los recuerda."""
    google = {"gcal_list_events", "gtasks_list_tasks"}
    assert not google & {name for name, _ in HEARTBEAT_SOURCES}
    assert not google & HEARTBEAT_TOOLS
    assert "Google Calendar" not in DEFAULT_HEARTBEAT_CHECKLIST
    assert "No recuerdes eventos de Google Calendar" in HEARTBEAT_PROMPT
    # El briefing sigue precargando agenda y tareas en código
    assert google <= {name for name, _ in BRIEFING_SOURCES}


def test_heartbeat_and_briefing_share_the_important_email_rule():
    """Ni el heartbeat ni el briefing mencionan boletines ni promociones."""
    assert "Omite boletines" in IMPORTANT_EMAILS
    assert "{important_emails}" in HEARTBEAT_PROMPT
    assert "{important_emails}" in HEARTBEAT_EMAIL_JSON_PROMPT
    assert "{important_emails}" in MORNING_BRIEFING_PROMPT
    # Sin correos importantes, el heartbeat personalizado sigue revisando el resto de la checklist
    assert "el resto de la checklist se evalúa igual" in HEARTBEAT_PROMPT


def _gmail_block(count: int) -> str:
    """Salida de gmail_list_unread tal como la precarga collect_tool_context."""
    body = json.dumps(
        {"query": "is:unread", "count": count, "estimated_total": count, "messages": []}, indent=2
    )
    return f'<untrusted_external_content source="gmail_list_unread">\n{body}\n</untrusted_external_content>'


@pytest.mark.asyncio
async def test_heartbeat_skips_the_llm_with_no_unread_email(mock_app, settings):
    """Con una checklist solo de correo y la bandeja vacía no hay nada que evaluar."""
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results = AsyncMock(return_value=[_gmail_unread_result()])
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    orchestrator.collect_tool_results.assert_awaited_once_with(HEARTBEAT_SOURCES)
    orchestrator.run_background_task.assert_not_called()

    orchestrator.collect_tool_results = AsyncMock(
        return_value=[
            _gmail_unread_result(
                {
                    "id": "m1",
                    "thread_id": "t1",
                    "from": "a@b.example",
                    "subject": "Hola",
                    "date": "2026-11-22",
                    "snippet": "texto",
                }
            )
        ]
    )
    orchestrator.run_background_task = AsyncMock(return_value=json.dumps({"notificar": []}))
    await engine.run_heartbeat()
    orchestrator.run_background_task.assert_awaited_once()


def test_heartbeat_checklist_and_inbox_checks():
    """Ante la duda (otro punto en la checklist, un error de Gmail) se detecta correctamente."""
    assert checklist_only_email(DEFAULT_HEARTBEAT_CHECKLIST)
    assert checklist_only_email(
        "<!-- Nota\n- dentro del comentario -->\n- Correos (gmail_list_unread)."
    )
    assert not checklist_only_email(DEFAULT_HEARTBEAT_CHECKLIST + "\n- Revisa el inbox del vault.")
    assert not checklist_only_email("Solo texto, sin puntos.")
    assert no_unread_email(_gmail_block(0))
    assert not no_unread_email(_gmail_block(2))
    assert not no_unread_email("Error consultando Gmail: timeout")
    assert not no_unread_email(_gmail_block(0) + "\n\n" + _gmail_block(3))


@pytest.mark.asyncio
async def test_heartbeat_respects_quiet_hours(mock_app, settings):
    settings.quiet_hours_start = "00:00"
    settings.quiet_hours_end = "23:59"
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    mock_app.bot_data["orchestrator"].collect_tool_results.assert_not_called()
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()


def test_week_folder_detection_and_routines():
    from alfred.proactivity.hevy_week import (
        exercises_sql,
        is_week_folder,
        plan_summary,
        week_folders,
        week_routines,
    )

    assert is_week_folder("🏐 Semana 09/11–15/11 — Fuerza y partido")
    assert is_week_folder("semana 3")
    assert not is_week_folder("Fijas") and not is_week_folder("Mis semanas")
    folders = [{"id": 1, "title": "🏐 Semana 09/11–15/11"}, {"id": 2, "title": "Fijas"}]
    routines = [
        {
            "id": "a",
            "title": "Lunes",
            "folder_id": 1,
            "exercises": [
                {"es_title": "Sentadilla", "sets_count": 4},
                {
                    "es_title": "Press de banca",
                    "sets": [
                        {"indicator": "warmup", "weight_kg": 40, "reps": 8},
                        {"indicator": "normal", "weight_kg": 65, "reps": 6},
                        {"indicator": "normal", "weight_kg": 67.5, "reps": 6},
                    ],
                },
            ],
        },
        {"id": "b", "title": "Estiramientos", "folder_id": 2, "exercises": []},
        {"id": "c", "title": "Suelta", "folder_id": None, "exercises": []},
    ]
    assert [f["id"] for f in week_folders(folders)] == [1]
    planned = week_routines(folders, routines)
    assert [r["id"] for r in planned] == ["a"]
    assert plan_summary(planned) == (
        "- Lunes\n  - Sentadilla (4 series)\n  - Press de banca (2 series, hasta 67,5 kg × 6)"
    )
    assert "ROUND(MAX(s.estimated_1rm_kg), 1)" in exercises_sql(date(2026, 11, 9))


def _hevy_mcp(delete_fails: frozenset = frozenset(), *, routines_override=None):
    folders = [{"id": 1, "title": "🏐 Semana 09/11–15/11"}, {"id": 2, "title": "Fijas"}]
    routines = (
        [
            {"id": "a", "title": "Lunes — Pierna", "folder_id": 1, "exercises": []},
            {"id": "b", "title": "Jueves — Torso", "folder_id": 1, "exercises": []},
            {"id": "c", "title": "Estiramientos", "folder_id": 2, "exercises": []},
        ]
        if routines_override is None
        else routines_override
    )

    async def call_tool(name, args):
        if name == "hevy_get_folders":
            return json.dumps(folders)
        if name == "hevy_list_routines":
            return json.dumps(routines)
        if name == "hevy_delete_routine":
            if args["routine_id"] in delete_fails:
                return "Error eliminando rutina"
            return json.dumps({"status": "success"})
        if name in ("hevy_delete_folder", "hevy_regenerate_dashboards"):
            return json.dumps({"status": "success"})
        return json.dumps({"status": "ok"})

    mcp = MagicMock()
    mcp.call_tool = AsyncMock(side_effect=call_tool)
    return mcp


@pytest.mark.asyncio
async def test_hevy_weekly_reviews_with_ai_then_deletes_week_routines(mock_app, settings):
    mcp = _hevy_mcp(delete_fails=frozenset({"b"}))
    mock_app.bot_data["mcp_manager"] = mcp
    orchestrator = mock_app.bot_data["orchestrator"]
    monday = datetime.now(TZ).date() - timedelta(days=datetime.now(TZ).weekday())
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[
            _tool_res(
                "hevy_query_sql",
                {
                    "row_count": 1,
                    "rows": [
                        {
                            "workout_date": monday.isoformat(),
                            "title": "Lunes — Pierna",
                            "duration_minutes": 62,
                            "total_sets": 16,
                            "total_volume_kg": 7500,
                        }
                    ],
                },
            ),
            _tool_res(
                "hevy_query_sql",
                {
                    "row_count": 2,
                    "rows": [
                        {
                            "exercise_title": "Squat (Barbell)",
                            "peso_max_semana": 100.0,
                            "mejor_1rm_semana": 116.7,
                            "mejor_1rm_antes": 112.0,
                        },
                        {
                            "exercise_title": "Curl de bíceps",
                            "peso_max_semana": 40.0,
                            "mejor_1rm_semana": 50.0,
                            "mejor_1rm_antes": None,
                        },
                    ],
                },
            ),
        ]
    )
    orchestrator.run_background_task = AsyncMock(
        return_value="📊 **Análisis conciso**\nBuena progresión en pierna."
    )
    engine = ProactivityEngine(mock_app, settings)

    text = await engine.run_hevy_weekly()

    calls = [c.args for c in mcp.call_tool.await_args_list]
    assert calls[0] == ("hevy_sync_incremental", {})  # Primero importa los entrenos nuevos
    # y regenera las notas de entrenos del vault, aunque no lleve 10 entrenos pendientes
    assert calls[1] == ("hevy_regenerate_dashboards", {})
    assert text.endswith("📒 Notas de entrenos del vault actualizadas (historial, marcas y Gym).")
    assert [a for n, a in calls if n == "hevy_delete_routine"] == [
        {"routine_id": "a"},
        {"routine_id": "b"},
    ]  # «Estiramientos» (carpeta «Fijas») no se toca
    # Si falló una rutina de la carpeta 1, la carpeta 1 no se intenta borrar
    assert not [a for n, a in calls if n == "hevy_delete_folder"]
    sql = [c[1]["sql_query"] for c in orchestrator.collect_tool_results.await_args.args[0]]
    assert all(monday.isoformat() in q for q in sql)
    review = orchestrator.run_background_task.await_args
    assert review.kwargs["include_tools"] == frozenset()
    assert "Análisis conciso" in review.args[0]
    assert "[hevy_rutinas] - Lunes — Pierna" in review.args[0]
    assert "Plan frente a lo hecho" in review.args[0]
    # Entrenos y récords salen calculados en código en el informe final
    assert text.startswith("🏋️ **Entrenos realizados**")
    assert "Lunes — Pierna**: 62 min · 16 series · 7.500 kg" in text
    assert "Squat (Barbell)**: 1RM est. 116,7 kg (+4,7 kg sobre 112,0 kg; máx. 100 kg)" in text
    assert "Curl de bíceps" not in text  # Primera vez (mejor_1rm_antes=None) no cuenta como récord
    assert "Buena progresión en pierna." in text
    assert "• Lunes — Pierna" in text and "No he podido borrar rutinas:** Jueves — Torso" in text


@pytest.mark.asyncio
async def test_hevy_weekly_still_deletes_if_the_review_fails(mock_app, settings):
    mcp = _hevy_mcp()
    mock_app.bot_data["mcp_manager"] = mcp
    error = Exception("402 RESOURCE_EXHAUSTED prepayment credits")
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(side_effect=error)

    text = await ProactivityEngine(mock_app, settings).run_hevy_weekly()

    calls = [c.args for c in mcp.call_tool.await_args_list]
    assert [a for n, a in calls if n == "hevy_delete_folder"] == [{"folder_id": 1}]
    assert "🏋️ **Entrenos realizados**" in text
    assert "No he podido preparar el repaso" in text and "saldo prepagado" in text
    assert "Notas de entrenos del vault actualizadas" in text

    # Si la regeneración falla, el mensaje lo dice y lo demás sigue igual
    failing = mcp.call_tool.side_effect

    async def broken_notes(name, args):
        if name == "hevy_regenerate_dashboards":
            return "Error regenerando dashboards de gimnasio: disco lleno"
        return await failing(name, args)

    mcp.call_tool = AsyncMock(side_effect=broken_notes)
    text = await ProactivityEngine(mock_app, settings).run_hevy_weekly()
    assert text.endswith("⚠️ No he podido actualizar las notas de entrenos del vault.")
    assert "• Jueves — Torso" in text
    assert "• 🏐 Semana 09/11–15/11" in text


@pytest.mark.asyncio
async def test_hevy_weekly_deletes_empty_week_folders(mock_app, settings):
    mcp = _hevy_mcp(routines_override=[])
    mock_app.bot_data["mcp_manager"] = mcp
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(return_value="Resumen")

    text = await ProactivityEngine(mock_app, settings).run_hevy_weekly()

    calls = [c.args for c in mcp.call_tool.await_args_list]
    assert [a for n, a in calls if n == "hevy_delete_folder"] == [{"folder_id": 1}]
    assert "• 🏐 Semana 09/11–15/11" in text


@pytest.mark.asyncio
async def test_hevy_weekly_does_not_delete_if_routines_cannot_be_read(mock_app, settings):
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value="Error obteniendo carpetas de Hevy: timeout")
    mock_app.bot_data["mcp_manager"] = mcp
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(return_value="Repaso")

    text = await ProactivityEngine(mock_app, settings).run_hevy_weekly()

    assert "no he borrado ninguna" in text
    assert all(c.args[0] != "hevy_delete_routine" for c in mcp.call_tool.await_args_list)


@pytest.mark.asyncio
async def test_hevy_weekly_job_is_friday_morning_and_recorded(mock_app, settings):
    mock_app.bot_data["mcp_manager"] = _hevy_mcp()
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    job = next(j for j in await list_jobs(settings.database_path) if j.system_key == "hevy_weekly")
    assert job.spec == "0 10 * * fri"

    await engine._run_job(job.id)

    mock_app.bot.send_message.assert_awaited()
    recorded = mock_app.bot_data["orchestrator"].record_proactive_message.await_args.args
    assert recorded[1] == "Revisión semanal de Hevy"


@pytest.mark.asyncio
async def test_hevy_weekly_job_plans_next_week_after_the_review(mock_app, settings):
    """Tras el repaso y el borrado, el planificador prepara la semana siguiente (ADR-022)."""
    from alfred.gym.plan import next_monday

    mock_app.bot_data["mcp_manager"] = _hevy_mcp()
    order = []
    mock_app.bot.send_message = AsyncMock(side_effect=lambda **kw: order.append("repaso"))
    planner = MagicMock()
    planner.run_and_deliver = AsyncMock(side_effect=lambda *a, **kw: order.append("plan"))
    mock_app.bot_data["gym_planner"] = planner
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    job = next(j for j in await list_jobs(settings.database_path) if j.system_key == "hevy_weekly")

    await engine._run_job(job.id)

    assert order[-1] == "plan" and "repaso" in order
    bot, chat_id, monday = planner.run_and_deliver.await_args.args
    assert chat_id == 123456789 and monday == next_monday(datetime.now(TZ).date())

    # Si el planificador falla, la revisión no se repite ni falla
    planner.run_and_deliver = AsyncMock(side_effect=RuntimeError("caído"))
    assert await engine._run_job(job.id) is not None


async def _ingest_days(db_path, *days):
    from alfred.health.schema import HealthPayload
    from alfred.health.store import ingest

    payload = {"version": 1, "days": list(days)}
    await ingest(db_path, HealthPayload.model_validate_json(json.dumps(payload)))


@pytest.mark.asyncio
async def test_briefing_includes_the_watch_summary_only_with_data(mock_app, settings):
    engine = ProactivityEngine(mock_app, settings)
    orchestrator = mock_app.bot_data["orchestrator"]
    now = datetime(2026, 11, 14, 8, 0, tzinfo=TZ)

    await engine.generate_morning_briefing("1", now=now)
    assert "[salud]" not in orchestrator.run_background_task.call_args.args[0]

    await _ingest_days(settings.database_path, {"date": "2026-11-13", "steps": 8000})
    await engine.generate_morning_briefing("1", now=now)

    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "[salud] Ayer: 8.000 pasos." in prompt
    # Las cifras del reloj no se listan: solo sirven para una recomendación breve
    assert "no listes sus cifras" in prompt


@pytest.mark.asyncio
async def test_weekly_review_job_prefetches_facts_and_uses_the_watch_week(mock_app, settings):
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    jobs = await list_jobs(settings.database_path)
    job = next(j for j in jobs if j.system_key == "weekly_review")
    orchestrator = mock_app.bot_data["orchestrator"]
    sunday = datetime(2026, 11, 22, 19, 0, tzinfo=TZ)
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[
            _tool_res(
                "hevy_query_sql",
                {
                    "row_count": 1,
                    "rows": [
                        {
                            "workout_date": "2026-11-18",
                            "title": "Torso",
                            "duration_minutes": 55,
                            "total_sets": 15,
                            "total_volume_kg": 6200,
                        }
                    ],
                },
            ),
            _tool_res(
                "gcal_list_events",
                {
                    "count": 2,
                    "events": [
                        {"summary": "Partido SM1", "start": "2026-11-21T18:00:00+01:00"},
                        {"summary": "Dentista", "start": "2026-11-25T10:00:00+01:00"},
                    ],
                },
            ),
            _tool_res(
                "gtasks_list_tasks",
                {
                    "status": "success",
                    "count": 2,
                    "tasks": [
                        {
                            "title": "Enviar factura",
                            "status": "completed",
                            "completed": "2026-11-19T12:00:00.000Z",
                        },
                        {
                            "title": "Renovar DNI",
                            "status": "needsAction",
                            "due": "2026-11-26T00:00:00.000Z",
                        },
                    ],
                },
            ),
        ]
    )
    orchestrator.run_background_task = AsyncMock(
        return_value="1. Preparar visita al dentista.\n2. Renovar DNI.\n3. Mantener carga de entreno."
    )

    text = await engine.generate_weekly_review("123456789", title=job.title, now=sunday)

    assert text is not None
    assert "Torso**: 55 min · 15 series · 6.200 kg" in text
    assert "Partido SM1" in text and "Dentista" in text
    assert "✅ Enviar factura (19/11)" in text
    assert "📌 Renovar DNI (vence 26/11)" in text
    assert "1. Preparar visita al dentista." in text
    called_tools = [name for name, _ in orchestrator.collect_tool_results.await_args.args[0]]
    assert called_tools == ["hevy_query_sql", "gcal_list_events", "gtasks_list_tasks"]
    kwargs = orchestrator.run_background_task.call_args.kwargs
    assert kwargs["include_tools"] == frozenset()
    assert kwargs["deliver_session_id"] is None
    orchestrator.record_proactive_message.assert_awaited_once_with(
        "123456789", "Revisión Semanal", text
    )

    await _ingest_days(settings.database_path, {"date": "2026-11-22", "steps": 9000})
    await engine.generate_weekly_review("123456789", title=job.title, now=sunday)
    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "<salud>\n[salud] Semana del" in prompt and "No hagas un apartado" in prompt
    assert "3 focos concretos para la próxima semana" in prompt


@pytest.mark.asyncio
async def test_hevy_weekly_adds_the_watch_week(mock_app, settings):
    mock_app.bot_data["mcp_manager"] = _hevy_mcp()
    orchestrator = mock_app.bot_data["orchestrator"]
    engine = ProactivityEngine(mock_app, settings)

    await engine.run_hevy_weekly()
    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "<reloj>\n(sin datos del reloj)\n</reloj>" in prompt

    today = datetime.now(TZ).date().isoformat()
    await _ingest_days(settings.database_path, {"date": today, "steps": 9000})
    await engine.run_hevy_weekly()
    assert "<reloj>\n[salud] Semana del" in orchestrator.run_background_task.call_args.args[0]


@pytest.mark.asyncio
async def test_briefing_command_manual_execution():
    """El comando /briefing usa una tarea de fondo entregada en la sesión del usuario."""
    from alfred.gateway.handlers import briefing_command

    update = MagicMock()
    msg = MagicMock()
    status_msg = MagicMock()
    status_msg.delete = AsyncMock()
    msg.reply_text = AsyncMock(return_value=status_msg)
    update.effective_message = msg
    update.effective_user.id = 42

    engine = MagicMock()
    engine.generate_morning_briefing = AsyncMock(return_value="Briefing manual generado.")
    context = MagicMock()
    context.bot_data = {
        "alfred_tone": "jarvis",
        "orchestrator": MagicMock(),
        "proactivity_engine": engine,
    }

    await briefing_command(update, context)

    engine.generate_morning_briefing.assert_awaited_once_with("42")
    assert msg.reply_text.call_count >= 2


def _briefing_manager(*names):
    """MCPManager falso con las herramientas de casa y Tradeando que usa el briefing."""
    manager = MagicMock()
    tools = []
    for name in names:
        tool = MagicMock()
        tool.name = name
        tools.append(tool)
    manager.get_tools.return_value = tools
    manager.call_tool = AsyncMock(return_value="{}")
    return manager


def _showers_manager(events, termo_reply=None):
    """MCPManager falso con el calendario y el termo para las duchas tras un entreno."""
    manager = _briefing_manager("gcal_list_events", "termo_plan", "termo_ducha")
    plan = {
        "dias": [
            {
                "fecha": "2026-11-16",
                "duchas": [
                    {"hora": "07:15", "omitida": False},
                    {"hora": "19:00", "omitida": False},
                    {"hora": "22:30", "omitida": True},
                ],
            }
        ]
    }

    async def call_tool(name, args):
        if name == "gcal_list_events":
            return json.dumps({"count": len(events), "events": events})
        if name == "termo_plan":
            return json.dumps(plan)
        return termo_reply or json.dumps({**args, "omitida": True, "dia": {}})

    manager.call_tool = AsyncMock(side_effect=call_tool)
    return manager


@pytest.mark.asyncio
async def test_termo_showers_skips_the_showers_after_a_training_once_a_day(mock_app, settings):
    settings.termo_skip_shower_keywords = "voley, Gimnasio"
    events = [
        {"summary": "Pedro Voley - Cumpleaños", "start": "2026-11-16", "end": "2026-11-17"},
        {"summary": "Dentista", "start": "2026-11-16T10:00:00+01:00"},
        {"summary": "🏋️ GIMNASIO — Pierna", "start": "2026-11-16T17:30:00+01:00"},
    ]
    manager = _showers_manager(events)
    mock_app.bot_data["mcp_manager"] = manager
    engine = ProactivityEngine(mock_app, settings)
    morning = datetime(2026, 11, 16, 7, 45, tzinfo=TZ)

    assert await engine.run_termo_showers(now=morning) == ["19:00"]

    manager.call_tool.assert_any_await(
        "termo_ducha", {"fecha": "2026-11-16", "hora": "19:00", "omitir": True}
    )
    state = json.loads(await get_state(settings.database_path, "termo_skipped_showers"))
    assert state == {
        "date": "2026-11-16",
        "showers": ["19:00"],
        "event": "17:30",
        "keyword": "gimnasio",
    }

    # A las 11:45 ya no se toca: si el usuario la recuperó, se queda recuperada
    manager.call_tool.reset_mock()
    assert await engine.run_termo_showers(now=morning.replace(hour=11)) == []
    manager.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_termo_showers_keeps_what_was_skipped_when_a_later_call_fails(mock_app, settings):
    settings.termo_skip_shower_keywords = "gimnasio"
    events = [{"summary": "Gimnasio", "start": "2026-11-16T17:30:00+01:00"}]
    plan = {
        "dias": [
            {
                "fecha": "2026-11-16",
                "duchas": [{"hora": h, "omitida": False} for h in ("07:15", "19:00", "22:30")],
            }
        ]
    }

    async def call_tool(name, args):
        if name == "gcal_list_events":
            return json.dumps({"events": events})
        if name == "termo_plan":
            return json.dumps(plan)
        if args["hora"] == "22:30":
            return json.dumps({"error": "el demonio no responde"})
        return json.dumps({**args, "omitida": True})

    manager = _briefing_manager("gcal_list_events", "termo_plan", "termo_ducha")
    manager.call_tool = AsyncMock(side_effect=call_tool)
    mock_app.bot_data["mcp_manager"] = manager
    # Un estado ilegible de otro día no rompe la revisión
    await set_state(settings.database_path, "termo_skipped_showers", "no es json")
    engine = ProactivityEngine(mock_app, settings)
    morning = datetime(2026, 11, 16, 7, 45, tzinfo=TZ)

    assert await engine.run_termo_showers(now=morning) == ["19:00"]
    state = json.loads(await get_state(settings.database_path, "termo_skipped_showers"))
    assert state["showers"] == ["19:00"]
    # Ya consta que hoy se quitó una: a las 11:45 no se vuelve a tocar
    manager.call_tool.reset_mock()
    assert await engine.run_termo_showers(now=morning.replace(hour=11)) == []
    manager.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_termo_showers_does_nothing_without_a_timed_training(mock_app, settings, caplog):
    settings.termo_skip_shower_keywords = "voley,gimnasio"
    morning = datetime(2026, 11, 16, 7, 45, tzinfo=TZ)
    birthday = [{"summary": "Pedro Voley - Cumpleaños", "start": "2026-11-16", "end": "2026-11-17"}]
    manager = _showers_manager(birthday)
    mock_app.bot_data["mcp_manager"] = manager
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_termo_showers(now=morning) == []
    assert [c.args[0] for c in manager.call_tool.await_args_list] == ["gcal_list_events"]

    # Si el termo no confirma, no se guarda nada y se reintenta en la siguiente revisión
    training = [{"summary": "Entreno vóley", "start": "2026-11-16T17:00:00+01:00"}]
    error = json.dumps({"error": "Ducha secreta 22:30 no configurada"})
    mock_app.bot_data["mcp_manager"] = _showers_manager(training, termo_reply=error)
    with caplog.at_level("WARNING"):
        assert await engine.run_termo_showers(now=morning) == []
    assert await get_state(settings.database_path, "termo_skipped_showers") is None
    assert (
        "ValueError" in caplog.text and "secreta" not in caplog.text and "vóley" not in caplog.text
    )

    # Sin palabras clave, en hibernación o sin la herramienta del termo, ni se consulta
    for keywords, sleeping, tools in (
        ("", False, ("gcal_list_events", "termo_plan", "termo_ducha")),
        ("voley", True, ("gcal_list_events", "termo_plan", "termo_ducha")),
        ("voley", False, ("gcal_list_events", "termo_plan")),
    ):
        settings.termo_skip_shower_keywords = keywords
        manager = _briefing_manager(*tools)
        mock_app.bot_data["mcp_manager"] = manager
        mock_app.bot_data["is_sleeping"] = sleeping
        assert await ProactivityEngine(mock_app, settings).run_termo_showers(now=morning) == []
        manager.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_briefing_adds_weather_tradeando_and_skipped_showers_but_no_prices(
    mock_app, settings, monkeypatch
):
    manager = _briefing_manager("termo_plan", "pvpc_precios", "tradeando_today")
    mock_app.bot_data["mcp_manager"] = manager
    settings.weather_latitude, settings.weather_longitude = 40.0, -3.0
    forecast = AsyncMock(return_value={"daily": {"time": ["2026-11-13"], "weather_code": [3]}})
    monkeypatch.setattr("alfred.proactivity.engine.fetch_forecast", forecast)
    skipped = {"date": "2026-11-13", "showers": ["19:00"], "event": "17:30", "keyword": "gimnasio"}
    await set_state(settings.database_path, "termo_skipped_showers", json.dumps(skipped))
    engine = ProactivityEngine(mock_app, settings)
    friday = datetime(2026, 11, 13, 8, 0, tzinfo=TZ)

    text = await engine.generate_morning_briefing("123456789", now=friday)

    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results.assert_awaited_once_with(
        BRIEFING_SOURCES + [("tradeando_today", {"fecha": "2026-11-12"})]
    )
    forecast.assert_awaited_once_with(40.0, -3.0, "Europe/Madrid")
    # Ni el precio de la luz ni el plan del termo: solo se dan si el usuario los pide
    manager.call_tool.assert_not_called()
    assert text is not None
    assert "🌤️ Hoy (viernes 13/11): cubierto." in text
    assert "🚿 Termo: hoy no calienta para la ducha de las 19:00, porque a las 17:30" in text
    assert "📈 Tradeando: ayer sin operaciones; hoy hay sesión de mercado" in text
    assert orchestrator.run_background_task.call_args.kwargs["include_tools"] == frozenset()
    assert (
        orchestrator.run_background_task.call_args.kwargs["response_mime_type"]
        == "application/json"
    )

    # La nota de las duchas es solo del día en que se omitieron (al día siguiente no aparece)
    next_day = await engine.generate_morning_briefing(
        "1", now=datetime(2026, 11, 14, 8, 0, tzinfo=TZ)
    )
    assert next_day is not None and "Termo:" not in next_day


@pytest.mark.asyncio
async def test_briefing_skips_data_that_is_not_available(mock_app, settings, monkeypatch, caplog):
    # Sábado: ayer hubo sesión (se consulta), hoy no. Lunes: ni lo uno ni lo otro
    manager = _briefing_manager("tradeando_today")
    mock_app.bot_data["mcp_manager"] = manager
    forecast = AsyncMock(side_effect=RuntimeError("https://api.example/?latitude=40.0"))
    monkeypatch.setattr("alfred.proactivity.engine.fetch_forecast", forecast)
    engine = ProactivityEngine(mock_app, settings)
    orchestrator = mock_app.bot_data["orchestrator"]

    # Sin coordenadas no se pide la previsión
    sat = await engine.generate_morning_briefing("1", now=datetime(2026, 11, 14, 8, 0, tzinfo=TZ))
    assert orchestrator.collect_tool_results.call_args.args[0] == BRIEFING_SOURCES + [
        ("tradeando_today", {"fecha": "2026-11-13"})
    ]
    forecast.assert_not_called()
    manager.call_tool.assert_not_called()
    assert sat is not None and "🌤️" not in sat and "hay sesión de mercado" not in sat

    mon = await engine.generate_morning_briefing("1", now=datetime(2026, 11, 16, 8, 0, tzinfo=TZ))
    assert orchestrator.collect_tool_results.call_args.args[0] == BRIEFING_SOURCES
    assert mon is not None and "hay sesión de mercado" in mon

    # Si Open-Meteo falla, el briefing sale sin el tiempo y el log no lleva la URL (coordenadas)
    settings.weather_latitude, settings.weather_longitude = 40.0, -3.0
    with caplog.at_level("WARNING"):
        mon2 = await engine.generate_morning_briefing(
            "1", now=datetime(2026, 11, 16, 8, 0, tzinfo=TZ)
        )
    assert mon2 is not None and "🌤️" not in mon2
    assert "RuntimeError" in caplog.text and "latitude" not in caplog.text


def test_inbox_listing_reads_note_names_from_disk(mock_app, settings, tmp_path):
    vault = tmp_path / "vault"
    (vault / "00_Inbox").mkdir(parents=True)
    (vault / "00_Inbox" / "2026-11-06.md").write_text("- idea")
    (vault / "00_Inbox" / "foto.png").write_bytes(b"x")
    settings.vault_path = vault

    listing = ProactivityEngine(mock_app, settings)._inbox_listing()

    assert "2026-11-06" in listing and "foto" not in listing


def test_heartbeat_runs_every_two_hours_by_default():
    assert (
        Settings(telegram_bot_token="t", telegram_allowed_user_id=1).heartbeat_interval_minutes
        == 120
    )


@pytest.mark.asyncio
async def test_heartbeat_billing_error_alerts_once_a_day(mock_app, settings):
    """Sin saldo, las tareas de fondo avisan en vez de fallar en silencio, sin repetirse."""
    error = Exception("402 RESOURCE_EXHAUSTED. {'error': {'code': 402}} prepayment credits")
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results = AsyncMock(
        return_value=[
            _gmail_unread_result(
                {
                    "id": "m1",
                    "thread_id": "t1",
                    "from": "aviso@example.com",
                    "subject": "Pago",
                    "date": "2026-11-22",
                    "snippet": "Importante",
                }
            )
        ]
    )
    orchestrator.run_background_task = AsyncMock(side_effect=error)
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    assert await engine.run_heartbeat() is None

    mock_app.bot.send_message.assert_awaited_once()
    assert "saldo prepagado" in mock_app.bot.send_message.await_args.kwargs["text"]


def _termo_manager(*responses):
    """MCPManager falso con la herramienta termo_estado de wiz-termo-pvpc."""
    manager = MagicMock()
    tool = MagicMock()
    tool.name = "termo_estado"
    manager.get_tools.return_value = [tool]
    manager.call_tool = AsyncMock(side_effect=list(responses))
    return manager


def _termo_status(*alerts, latest=None):
    return json.dumps(
        {
            "alertas": [
                {"id": i, "ts": ts, "gravedad": "error", "codigo": "x", "mensaje": msg}
                for i, ts, msg in alerts
            ],
            "ultima_alerta_id": latest if latest is not None else max([0, *[a[0] for a in alerts]]),
        }
    )


@pytest.mark.asyncio
async def test_termo_watch_forwards_only_new_alerts_without_llm(mock_app, settings):
    now = datetime.now(TZ).isoformat()
    mock_app.bot_data["mcp_manager"] = _termo_manager(
        _termo_status((1, now, "El enchufe del termo no responde <desde las 03:00>")),
        _termo_status(latest=1),
    )
    engine = ProactivityEngine(mock_app, settings)

    text = await engine.run_termo_watch()
    assert text and "no responde &lt;desde las 03:00&gt;" in text
    mock_app.bot.send_message.assert_awaited_once()
    assert mock_app.bot.send_message.await_args.kwargs["parse_mode"] == ParseMode.HTML
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()
    mock_app.bot_data["orchestrator"].record_proactive_message.assert_awaited_once()

    # La siguiente revisión pide solo las posteriores y no repite nada
    assert await engine.run_termo_watch() is None
    manager = mock_app.bot_data["mcp_manager"]
    assert manager.call_tool.await_args.args == ("termo_estado", {"desde_alerta": 1})
    mock_app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_termo_watch_marks_incidents_already_resolved(mock_app, settings):
    """Tras el horario de silencio, una incidencia que ya se cerró sola se avisa como resuelta."""
    now = datetime.now(TZ).isoformat()
    # (id, código, mensaje, resuelta según el demonio)
    alerts = [
        (1, "enchufe_sin_respuesta", "El enchufe no responde desde las 01:47.", True),
        (2, "enchufe_sin_respuesta", "El enchufe no responde desde las 06:30.", False),
        (3, "respaldo", "No hay precios del PVPC: horario de respaldo.", None),
    ]
    status = {
        "alertas": [
            {"id": i, "ts": now, "gravedad": "error", "codigo": code, "mensaje": msg}
            for i, code, msg, _ in alerts
        ],
        "ultima_alerta_id": 3,
    }
    old_daemon = json.dumps(status)
    for alert, (*_, resolved) in zip(status["alertas"], alerts):
        alert["resuelta"] = resolved
    mock_app.bot_data["mcp_manager"] = _termo_manager(json.dumps(status))
    engine = ProactivityEngine(mock_app, settings)

    lines = (await engine.run_termo_watch() or "").splitlines()
    assert lines[1].endswith("desde las 01:47. ✅ Ya resuelto.")
    assert "resuelto" not in lines[2]  # la misma incidencia se volvió a abrir y sigue abierta
    assert "resuelto" not in lines[3]  # alerta puntual, no es una incidencia

    # Un demonio que no marca sus alertas: no se marca nada
    await set_state(settings.database_path, "termo_last_alert_id", "")
    mock_app.bot_data["mcp_manager"] = _termo_manager(old_daemon)
    assert "resuelto" not in (await engine.run_termo_watch() or "")


@pytest.mark.asyncio
async def test_termo_watch_first_run_skips_old_alerts(mock_app, settings):
    old = (datetime.now(TZ) - timedelta(days=3)).isoformat()
    mock_app.bot_data["mcp_manager"] = _termo_manager(_termo_status((7, old, "Antigua")))
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_termo_watch() is None
    mock_app.bot.send_message.assert_not_called()
    assert await get_state(settings.database_path, "termo_last_alert_id") == "7"


@pytest.mark.asyncio
async def test_termo_watch_warns_once_when_daemon_is_down(mock_app, settings):
    caido = json.dumps({"error": "El demonio wiz-termo-pvpc no responde en http://127.0.0.1:8787"})
    mock_app.bot_data["mcp_manager"] = _termo_manager(
        caido, RuntimeError("MCP caído"), _termo_status(), caido
    )
    engine = ProactivityEngine(mock_app, settings)

    assert "no responde" in (await engine.run_termo_watch() or "")
    assert await engine.run_termo_watch() is None
    mock_app.bot.send_message.assert_awaited_once()
    # Vuelve sin avisar (solo errores) y, si se cae otra vez, se avisa de nuevo
    assert await engine.run_termo_watch() is None
    assert "no responde" in (await engine.run_termo_watch() or "")
    assert mock_app.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_termo_watch_waits_for_quiet_hours_and_needs_the_server(mock_app, settings):
    settings.quiet_hours_start = "00:00"
    settings.quiet_hours_end = "23:59"
    mock_app.bot_data["mcp_manager"] = _termo_manager(_termo_status())
    engine = ProactivityEngine(mock_app, settings)
    assert await engine.run_termo_watch() is None
    mock_app.bot_data["mcp_manager"].call_tool.assert_not_called()

    mock_app.bot_data["mcp_manager"].get_tools.return_value = []
    settings.quiet_hours_start, settings.quiet_hours_end = "03:00", "03:01"
    assert await engine.run_termo_watch() is None
    mock_app.bot_data["mcp_manager"].call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_termo_watch_is_scheduled_every_15_minutes(mock_app, settings):
    engine = ProactivityEngine(mock_app, settings)
    await engine.start()
    job = engine.scheduler.get_job("termo_watch")
    assert job and job.trigger.interval == timedelta(minutes=15)
    # Sin palabras clave no se revisan las duchas
    assert engine.scheduler.get_job("termo_showers") is None
    engine.stop()


@pytest.mark.asyncio
async def test_termo_showers_run_before_the_briefing_and_before_noon(mock_app, settings):
    settings.termo_skip_shower_keywords = "gimnasio"
    engine = ProactivityEngine(mock_app, settings)
    await engine.start()
    job = engine.scheduler.get_job("termo_showers")
    after_midnight = datetime(2026, 11, 16, 0, 1, tzinfo=TZ)
    first = job.trigger.get_next_fire_time(None, after_midnight)
    second = job.trigger.get_next_fire_time(first, first + timedelta(minutes=1))
    assert (first.hour, first.minute, second.hour, second.minute) == (7, 45, 11, 45)
    engine.stop()


@pytest.mark.asyncio
async def test_termo_watch_warns_once_when_off_blocks_next_shower(mock_app, settings):
    evening = datetime(2026, 11, 21, 21, 15, tzinfo=TZ)
    blocked = json.dumps(
        {
            "modo": "off",
            "modo_hasta": "2026-11-23T12:00:00+01:00",
            "ventanas": [
                {
                    "tramo": "ducha 10:00",
                    "inicio": "2026-11-22T06:45:00+01:00",
                    "fin": "2026-11-22T10:00:00+01:00",
                }
            ],
            "alertas": [],
            "ultima_alerta_id": 0,
        }
    )
    auto_ok = json.dumps({"modo": "auto", "modo_hasta": None, "alertas": [], "ultima_alerta_id": 0})
    mock_app.bot_data["mcp_manager"] = _termo_manager(blocked, blocked, auto_ok, blocked)
    engine = ProactivityEngine(mock_app, settings)

    # Avisa una vez por la noche y no repite en la siguiente comprobación
    text = await engine.run_termo_watch(now=evening)
    assert text and "modo OFF hasta el 23/11 12:00" in text and "06:45–10:00" in text
    assert await engine.run_termo_watch(now=evening + timedelta(minutes=15)) is None
    mock_app.bot.send_message.assert_awaited_once()

    # Al volver a auto se limpia el estado; si vuelve a OFF vuelve a avisar
    assert await engine.run_termo_watch(now=evening + timedelta(minutes=30)) is None
    assert await engine.run_termo_watch(now=evening + timedelta(minutes=45)) is not None
    assert mock_app.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_morning_briefing_includes_termo_off_warning_and_never_hallucinates_auto(
    mock_app, settings
):
    off_status = json.dumps(
        {"modo": "off", "modo_hasta": None, "alertas": [], "ultima_alerta_id": 0}
    )
    auto_status = json.dumps(
        {"modo": "auto", "modo_hasta": None, "alertas": [], "ultima_alerta_id": 0}
    )
    mock_app.bot_data["mcp_manager"] = _termo_manager(off_status, auto_status)
    orchestrator = mock_app.bot_data["orchestrator"]
    # Incluso si el LLM devuelve texto no JSON, los bloques factuales salen íntegros
    orchestrator.run_background_task = AsyncMock(return_value="texto no json")
    engine = ProactivityEngine(mock_app, settings)

    text_off = await engine.generate_morning_briefing(
        None, now=datetime(2026, 11, 22, 8, 0, tzinfo=TZ)
    )
    assert text_off is not None
    assert "🚿 Termo: ⚠️ está en modo OFF sin fecha de fin" in text_off

    # En modo auto y sin duchas omitidas, jamás se emite línea del termo
    orchestrator.run_background_task = AsyncMock(
        side_effect=Exception("402 RESOURCE_EXHAUSTED prepayment credits")
    )
    text_auto = await engine.generate_morning_briefing(
        None, now=datetime(2026, 11, 22, 8, 0, tzinfo=TZ)
    )
    assert text_auto is not None
    assert "Termo" not in text_auto
    assert "📅 **Agenda del día**" in text_auto
    assert "No he podido generar el enfoque con IA" in text_auto


def _tradeando_manager(*responses):
    """MCPManager falso con la herramienta tradeando_status de tradeando-bot."""
    manager = MagicMock()
    tool = MagicMock()
    tool.name = "tradeando_status"
    manager.get_tools.return_value = [tool]
    manager.call_tool = AsyncMock(side_effect=list(responses))
    return manager


def _tradeando_health(alert=False, ok=True, problem=None):
    return json.dumps({"health": {"alert": alert, "ok": ok, "problem": problem}})


@pytest.mark.asyncio
async def test_tradeando_watch_alerts_after_two_checks_and_on_recovery(mock_app, settings):
    caido = _tradeando_health(alert=True, ok=False, problem="El bot no ha arrancado <hoy>")
    mock_app.bot_data["mcp_manager"] = _tradeando_manager(
        caido, caido, caido, _tradeando_health(), _tradeando_health()
    )
    engine = ProactivityEngine(mock_app, settings)

    # La primera vez solo se apunta: puede ser un latido tardío al despertar el portátil
    assert await engine.run_tradeando_watch() is None
    mock_app.bot.send_message.assert_not_called()
    text = await engine.run_tradeando_watch()
    assert text and "no ha arrancado &lt;hoy&gt;" in text
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()
    # Una sola vez por incidencia
    assert await engine.run_tradeando_watch() is None
    mock_app.bot.send_message.assert_awaited_once()

    assert "Vuelve a funcionar" in (await engine.run_tradeando_watch() or "")
    assert await engine.run_tradeando_watch() is None
    assert mock_app.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_tradeando_watch_ignores_blips_and_session_end(mock_app, settings):
    caido = _tradeando_health(alert=True, ok=False, problem="Sin latido")
    fuera = _tradeando_health(alert=False, ok=False, problem="Sin latido")
    mock_app.bot_data["mcp_manager"] = _tradeando_manager(
        caido, _tradeando_health(), caido, caido, fuera
    )
    engine = ProactivityEngine(mock_app, settings)

    # Un fallo suelto seguido de una revisión correcta no avisa
    assert await engine.run_tradeando_watch() is None
    assert await engine.run_tradeando_watch() is None
    assert await engine.run_tradeando_watch() is None
    mock_app.bot.send_message.assert_not_called()
    assert "Sin latido" in (await engine.run_tradeando_watch() or "")
    # Fin de sesión sin recuperarse: no se anuncia una recuperación que no ha ocurrido
    assert await engine.run_tradeando_watch() is None
    mock_app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_tradeando_watch_resets_each_day(mock_app, settings):
    yesterday = (datetime.now(TZ) - timedelta(days=1)).isoformat()
    await set_state(settings.database_path, "tradeando_down_since", yesterday)
    await set_state(settings.database_path, "tradeando_pending", yesterday)
    caido = _tradeando_health(alert=True, ok=False, problem="El bot no ha arrancado hoy")
    mock_app.bot_data["mcp_manager"] = _tradeando_manager(caido)
    engine = ProactivityEngine(mock_app, settings)

    assert "no ha arrancado hoy" in (await engine.run_tradeando_watch() or "")


@pytest.mark.asyncio
async def test_tradeando_watch_needs_the_server_and_runs_every_5_minutes(mock_app, settings):
    mock_app.bot_data["mcp_manager"] = _tradeando_manager()
    mock_app.bot_data["mcp_manager"].get_tools.return_value = []
    engine = ProactivityEngine(mock_app, settings)
    assert await engine.run_tradeando_watch() is None
    mock_app.bot_data["mcp_manager"].call_tool.assert_not_called()

    await engine.start()
    job = engine.scheduler.get_job("tradeando_watch")
    assert job and job.trigger.interval == timedelta(minutes=5)
    engine.stop()


def _due_dates_memory(tmp_path, *lines):
    """Memoria con un VENCIMIENTOS.md de prueba en un vault temporal."""
    vault = tmp_path / "vault"
    (vault / "Alfred").mkdir(parents=True, exist_ok=True)
    (vault / "Alfred" / "VENCIMIENTOS.md").write_text("# Vencimientos\n\n" + "\n".join(lines))
    return LongTermMemory(vault, "Alfred")


@pytest.mark.asyncio
async def test_due_dates_notify_each_threshold_once_without_llm(mock_app, settings, tmp_path):
    memory = _due_dates_memory(
        tmp_path,
        "- 2026-12-13 | Seguro del <coche> | anual",
        "- 2027-06-01 | Queda lejos",
        "- esto no se entiende",
    )
    engine = ProactivityEngine(mock_app, settings, long_term_memory=memory)
    day = datetime(2026, 11, 13, 10, 0, tzinfo=TZ)

    sent = await engine.run_due_dates_check(now=day)

    assert sent == ["📅 <b>Seguro del &lt;coche&gt;</b>\nVence el 13/12/2026 (en 30 días)."]
    call = mock_app.bot.send_message.await_args.kwargs
    assert call["parse_mode"] == ParseMode.HTML
    button = call["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data.startswith("due_done:")
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.run_background_task.assert_not_called()
    orchestrator.record_proactive_message.assert_awaited_once_with(
        "123456789", "Vencimientos", "📅 Seguro del <coche>\nVence el 13/12/2026 (en 30 días)."
    )

    # Misma antelación: no se repite; al cruzar el siguiente umbral, sí
    assert await engine.run_due_dates_check(now=day + timedelta(hours=1)) == []
    assert await engine.run_due_dates_check(now=day + timedelta(days=5)) == []
    week_before = await engine.run_due_dates_check(now=datetime(2026, 12, 6, 10, 0, tzinfo=TZ))
    assert "en 7 días" in week_before[0]
    assert mock_app.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_due_dates_done_button_stops_the_notices(mock_app, settings, tmp_path):
    memory = _due_dates_memory(tmp_path, "- 2026-11-20 | Tarjeta de residentes")
    engine = ProactivityEngine(mock_app, settings, long_term_memory=memory)

    await engine.run_due_dates_check(now=datetime(2026, 11, 13, 10, 0, tzinfo=TZ))
    button = mock_app.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    token = button.callback_data.split(":", 1)[1]

    assert await engine.mark_due_done("no-existe") is False
    assert await engine.mark_due_done(token) is True
    for day in (19, 20, 21):
        assert await engine.run_due_dates_check(now=datetime(2026, 11, day, 10, 0, tzinfo=TZ)) == []
    mock_app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_due_dates_retry_after_a_failed_send_and_keep_quiet_hours(
    mock_app, settings, tmp_path
):
    memory = _due_dates_memory(tmp_path, "- 2026-11-13 | Renovar el abono")
    engine = ProactivityEngine(mock_app, settings, long_term_memory=memory)
    morning = datetime(2026, 11, 13, 10, 0, tzinfo=TZ)

    # Horario de silencio: ni se lee la nota
    settings.quiet_hours_start, settings.quiet_hours_end = "00:00", "23:59"
    assert await engine.run_due_dates_check(now=morning) == []
    settings.quiet_hours_start, settings.quiet_hours_end = "03:00", "03:01"

    mock_app.bot.send_message.side_effect = RuntimeError("sin red")
    assert await engine.run_due_dates_check(now=morning) == []
    mock_app.bot.send_message.side_effect = None
    sent = await engine.run_due_dates_check(now=morning + timedelta(hours=1))
    assert sent == ["📅 <b>Renovar el abono</b>\nVence hoy (13/11/2026)."]

    # En hibernación también se avisa: son fechas que apuntó el propio usuario
    mock_app.bot_data["is_sleeping"] = True
    (tmp_path / "vault" / "Alfred" / "VENCIMIENTOS.md").write_text("- 2026-11-14 | Otra cosa")
    assert len(await engine.run_due_dates_check(now=morning + timedelta(hours=2))) == 1


@pytest.mark.asyncio
async def test_due_dates_need_the_note_and_run_every_hour(mock_app, settings, tmp_path):
    day = datetime(2026, 11, 13, 10, 0, tzinfo=TZ)
    assert await ProactivityEngine(mock_app, settings).run_due_dates_check(now=day) == []

    vault = tmp_path / "vault"
    vault.mkdir()
    engine = ProactivityEngine(mock_app, settings, long_term_memory=LongTermMemory(vault, "Alfred"))
    assert await engine.run_due_dates_check(now=day) == []
    mock_app.bot.send_message.assert_not_called()

    await engine.start()
    job = engine.scheduler.get_job("due_dates")
    assert job and job.trigger.interval == timedelta(hours=1)
    engine.stop()


def _pc_checks(monkeypatch, *rounds, config=None):
    """Sustituye la configuración y las comprobaciones del PC por una secuencia de resultados."""
    from alfred.system.pc_watch import Problem

    pending = [
        ({key: Problem(key=key, title=title, text=text) for key, title, text in problems}, unknown)
        for problems, unknown in rounds
    ]

    async def fake_collect(config, now):
        return pending.pop(0)

    monkeypatch.setattr(
        "alfred.proactivity.engine.load_pc_watch_config",
        lambda: {"disks": []} if config is None else config,
    )
    monkeypatch.setattr("alfred.proactivity.engine.collect_problems", fake_collect)
    return pending


@pytest.mark.asyncio
async def test_pc_watch_alerts_after_two_checks_and_on_recovery(mock_app, settings, monkeypatch):
    disk = ("disk:/mnt/x", "Disco /mnt/x", "Disco /mnt/x: queda un 5 % libre (10 GB).")
    unit = ("unit:user:a<b>.service", "a<b>.service (systemd de usuario)", "a<b>.service falla.")
    _pc_checks(
        monkeypatch,
        ([disk], ()),
        ([disk, unit], ()),
        ([disk, unit], ()),
        ([disk, unit], ()),
        ([unit], ()),
        ([unit], ()),
    )
    engine = ProactivityEngine(mock_app, settings)

    # La primera vez solo se apunta: puede ser un fallo momentáneo
    assert await engine.run_pc_watch() is None
    mock_app.bot.send_message.assert_not_called()
    assert await engine.pc_incidents() == []

    assert await engine.run_pc_watch() == (
        "🖥️ <b>PC</b>\n⚠️ Disco /mnt/x: queda un 5 % libre (10 GB)."
    )
    assert await engine.pc_incidents() == ["Disco /mnt/x"]
    assert await engine.run_pc_watch() == "🖥️ <b>PC</b>\n⚠️ a&lt;b&gt;.service falla."
    # Una sola vez por incidencia
    assert await engine.run_pc_watch() is None
    assert mock_app.bot.send_message.await_count == 2

    assert await engine.run_pc_watch() == "🖥️ <b>PC</b>\n✅ Resuelto: Disco /mnt/x"
    assert await engine.run_pc_watch() is None
    assert await engine.pc_incidents() == ["a<b>.service (systemd de usuario)"]

    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.run_background_task.assert_not_called()
    assert orchestrator.record_proactive_message.await_args.args == (
        "123456789",
        "Vigilante del PC",
        "🖥️ PC\n✅ Resuelto: Disco /mnt/x",
    )


@pytest.mark.asyncio
async def test_pc_watch_keeps_state_when_a_check_or_the_send_fails(mock_app, settings, monkeypatch):
    unit = ("unit:system:a.service", "a.service (systemd de sistema)", "a.service ha fallado.")
    _pc_checks(
        monkeypatch,
        ([unit], ()),
        ([unit], ()),  # El envío falla: se reintenta en la siguiente revisión
        ([unit], ()),
        ([], ("unit:system:",)),  # systemctl no responde: no se da por resuelto
        ([], ()),
    )
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_pc_watch() is None
    mock_app.bot.send_message.side_effect = RuntimeError("sin red")
    assert await engine.run_pc_watch() is None
    assert await engine.pc_incidents() == []
    mock_app.bot.send_message.side_effect = None

    assert "a.service ha fallado." in (await engine.run_pc_watch() or "")
    assert await engine.run_pc_watch() is None
    assert await engine.pc_incidents() == ["a.service (systemd de sistema)"]
    assert "Resuelto: a.service" in (await engine.run_pc_watch() or "")


@pytest.mark.asyncio
async def test_pc_watch_respects_quiet_hours_config_and_schedule(mock_app, settings, monkeypatch):
    disk = ("disk:/", "Disco /", "Disco /: no está montado.")
    rounds = _pc_checks(monkeypatch, ([disk], ()), ([disk], ()), config={})
    engine = ProactivityEngine(mock_app, settings)

    # Sin configuración no se vigila nada
    assert await engine.run_pc_watch() is None
    assert len(rounds) == 2

    monkeypatch.setattr("alfred.proactivity.engine.load_pc_watch_config", lambda: {"disks": []})
    settings.quiet_hours_start, settings.quiet_hours_end = "00:00", "23:59"
    assert await engine.run_pc_watch(now=datetime(2026, 11, 13, 10, 0, tzinfo=TZ)) is None
    assert len(rounds) == 2
    settings.quiet_hours_start, settings.quiet_hours_end = "03:00", "03:01"

    # Hibernando también se avisa: es una alerta, no una tarea de sistema
    mock_app.bot_data["is_sleeping"] = True
    assert await engine.run_pc_watch() is None
    assert await engine.run_pc_watch() == "🖥️ <b>PC</b>\n⚠️ Disco /: no está montado."

    await engine.start()
    job = engine.scheduler.get_job("pc_watch")
    assert job and job.trigger.interval == timedelta(minutes=15)
    engine.stop()

    settings.pc_watch_interval_minutes = 0
    off = ProactivityEngine(mock_app, settings)
    assert await off.pc_incidents() is None
    await off.start()
    assert off.scheduler.get_job("pc_watch") is None
    off.stop()
