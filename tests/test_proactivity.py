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
from alfred.mcp.client import parse_mcp_json
from alfred.memory.db import get_state, init_db, set_state
from alfred.memory.longterm import LongTermMemory
from alfred.memory.schedules import add_job, get_job, list_jobs
from alfred.proactivity.engine import (
    BRIEFING_SOURCES,
    ProactivityEngine,
    is_quiet_time,
    parse_when,
)
from alfred.proactivity.heartbeat import checklist_only_email, no_unread_email
from alfred.proactivity.prompts import (
    HEARTBEAT_EMAIL_JSON_PROMPT,
    HEARTBEAT_PROMPT,
    IMPORTANT_EMAILS,
    MORNING_BRIEFING_PROMPT,
)
from alfred.proactivity.watchers import (
    DEFAULT_HEARTBEAT_CHECKLIST,
    DUE_DATES_WATCHER,
    HEARTBEAT_SOURCES,
    HEARTBEAT_TOOLS,
    HEARTBEAT_WATCHER,
    PC_WATCH_STATE_KEY,
    TERMO_SHOWERS_WATCHER,
)

TZ = ZoneInfo("Europe/Madrid")


def _tool_res(name: str, payload, *, is_error: bool = False) -> ToolResult:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    wrapped = f'<untrusted_external_content source="{name}">\n{body}\n</untrusted_external_content>'
    return ToolResult(call_id=f"prefetch_{name}", name=name, content=wrapped, is_error=is_error)


def _default_collect_results(calls, **_kwargs):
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

    sent = await engine.run_watcher(HEARTBEAT_WATCHER)
    assert len(sent) == 1
    alert = sent[0]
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
    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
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
    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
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

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
    assert await get_state(settings.database_path, "heartbeat_seen_email_ids") is None

    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps({"notificar": [{"id": "m9", "motivo": "Llamar hoy"}]})
    )
    mock_app.bot.send_message = AsyncMock(side_effect=RuntimeError("sin red"))
    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
    assert await get_state(settings.database_path, "heartbeat_seen_email_ids") is None

    mock_app.bot.send_message = AsyncMock()
    sent = await engine.run_watcher(HEARTBEAT_WATCHER)
    assert len(sent) == 1 and "Urgente" in sent[0]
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

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == ["Hay una nota urgente en el inbox."]
    assert orchestrator.run_background_task.call_args.kwargs["include_tools"] == HEARTBEAT_TOOLS
    recent = json.loads(await get_state(settings.database_path, "heartbeat_recent") or "[]")
    assert len(recent) == 1 and "nota urgente" in recent[0]

    await engine.run_watcher(HEARTBEAT_WATCHER)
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

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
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
    await engine.run_watcher(HEARTBEAT_WATCHER)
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

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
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


def _wire_mcp(manager: MagicMock) -> MagicMock:
    """Añade `has_tool` y `call_json` a un doble de MCPManager basado en `get_tools`/`call_tool`."""
    manager.has_tool = MagicMock(
        side_effect=lambda name: any(t.name == name for t in manager.get_tools())
    )

    async def _call_json(name, args=None):
        return parse_mcp_json(name, await manager.call_tool(name, dict(args or {})))

    manager.call_json = AsyncMock(side_effect=_call_json)
    return manager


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
    mcp.get_tools.return_value = []
    mcp.call_tool = AsyncMock(side_effect=call_tool)
    return _wire_mcp(mcp)


@pytest.mark.asyncio
async def test_hevy_weekly_reviews_with_ai_then_deletes_week_routines(mock_app, settings):
    mcp = _hevy_mcp(delete_fails=frozenset({"b"}))
    mock_app.bot_data["mcp_manager"] = mcp
    orchestrator = mock_app.bot_data["orchestrator"]
    friday = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
    monday = friday.date() - timedelta(days=friday.weekday())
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

    text = await engine.run_hevy_weekly(now=friday)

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
    assert len(sql) == 3 and all(monday.isoformat() in q for q in sql)
    review = orchestrator.run_background_task.await_args
    assert review.kwargs["include_tools"] == frozenset()
    assert "Análisis conciso" in review.args[0]
    assert "[hevy_plan]" in review.args[0]
    assert "❌ **No realizada:** Jueves — Torso" in review.args[0]
    # Entrenos, récords y cruce plan vs hecho salen calculados en código en el informe final
    assert text.startswith("🏋️ **Entrenos realizados**")
    assert "- **lun 23/11 — Pierna**: 62 min · 16 series · 7.500 kg" in text
    assert "Squat (Barbell)**: 1RM est. 116,7 kg (+4,7 kg sobre 112,0 kg; máx. 100 kg)" in text
    assert "Curl de bíceps" not in text  # Primera vez (mejor_1rm_antes=None) no cuenta como récord
    assert "📋 **Plan frente a lo hecho**" in text
    assert "✅ **Completada según plan:** Lunes — Pierna" in text
    assert "❌ **No realizada:** Jueves — Torso" in text
    assert "Buena progresión en pierna." in text
    assert "• Lunes — Pierna" in text and "No he podido borrar rutinas:** Jueves — Torso" in text


def test_hevy_weekly_regression_27_nov_missed_thursday_and_exercise_deviations():
    """Regresión 2026-11-27: el jueves no se entrenó y hubo desviaciones en lunes y martes."""
    from alfred.proactivity.hevy_week import format_plan_vs_actual, format_week_workouts

    monday = date(2026, 11, 23)
    planned = [
        {
            "id": "r_thu",
            "title": "Jueves 26/11 — Jueves 26/11 — Plio, isométrico, potencia y tracciones",
            "folder_id": 1,
            "exercises": [
                {
                    "title": "Hang Clean",
                    "es_title": "Cargada Colgante",
                    "sets": [{"indicator": "normal", "weight_kg": 67.5, "reps": 2}] * 2,
                }
            ],
        },
        {
            "id": "r_mon",
            "title": "Lunes 23/11 — Lunes 23/11 — Fuerza de pierna + potencia y plio (ATG)",
            "folder_id": 1,
            "exercises": [
                {
                    "title": "Air Bike",
                    "es_title": "Bicicleta de Aire",
                    "sets": [{"indicator": "warmup", "duration_seconds": 240}],
                },
                {
                    "title": "Hang Clean",
                    "es_title": "Cargada Colgante",
                    "sets": [{"indicator": "normal", "weight_kg": 67.5, "reps": 2}] * 2,
                },
                {
                    "title": "Squat (Barbell)",
                    "es_title": "Sentadilla (Barra)",
                    "sets": [{"indicator": "normal", "weight_kg": 90.0, "reps": 5}] * 3,
                },
                {
                    "title": "Press Pierna Gym 80 Unilateral",
                    "es_title": "Press Pierna Gym 80 Unilateral",
                    "sets": [{"indicator": "normal", "weight_kg": 52.5, "reps": 8}],
                },
            ],
        },
        {
            "id": "r_tue",
            "title": "Martes 24/11 — Martes 24/11 — Tren superior e isométrico pre-pista",
            "folder_id": 1,
            "exercises": [
                {
                    "title": "Extensión De Cuádriceps Unilateral (Isométrico)",
                    "es_title": "Extensión De Cuádriceps Unilateral (Isométrico)",
                    "sets": [{"indicator": "normal", "weight_kg": 35.0, "duration_seconds": 45}]
                    * 2,
                },
                {
                    "title": "Bench Press (Barbell)",
                    "es_title": "Press de Banca (Barra)",
                    "sets": [{"indicator": "normal", "weight_kg": 72.5, "reps": 6}] * 3,
                },
            ],
        },
    ]
    workouts = [
        {
            "workout_date": "2026-11-23",
            "title": "Lunes 23/11 — Lunes 23/11 — Fuerza de pierna + potencia y plio (ATG)",
            "duration_minutes": 72,
            "total_sets": 23,
            "total_volume_kg": 4507.5,
        },
        {
            "workout_date": "2026-11-24",
            "title": "Martes 24/11 — Martes 24/11 — Tren superior e isométrico pre-pista",
            "duration_minutes": 34,
            "total_sets": 20,
            "total_volume_kg": 3633.0,
        },
    ]
    sets = [
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Hang Clean",
            "set_type": "normal",
            "weight_kg": 67.5,
            "reps": 2,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Hang Clean",
            "set_type": "normal",
            "weight_kg": 67.5,
            "reps": 1,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Squat (Barbell)",
            "set_type": "normal",
            "weight_kg": 90.0,
            "reps": 5,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Squat (Barbell)",
            "set_type": "normal",
            "weight_kg": 90.0,
            "reps": 5,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Squat (Barbell)",
            "set_type": "normal",
            "weight_kg": 90.0,
            "reps": 5,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-23",
            "workout_title": workouts[0]["title"],
            "exercise_title": "Press Pierna Gym 80 Unilateral",
            "set_type": "normal",
            "weight_kg": 52.5,
            "reps": 4,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-24",
            "workout_title": workouts[1]["title"],
            "exercise_title": "Extensión De Cuádriceps Unilateral (Isométrico)",
            "set_type": "normal",
            "weight_kg": 20.0,
            "reps": None,
            "duration_seconds": 40,
        },
        {
            "workout_date": "2026-11-24",
            "workout_title": workouts[1]["title"],
            "exercise_title": "Extensión De Cuádriceps Unilateral (Isométrico)",
            "set_type": "normal",
            "weight_kg": 20.0,
            "reps": None,
            "duration_seconds": 40,
        },
        {
            "workout_date": "2026-11-24",
            "workout_title": workouts[1]["title"],
            "exercise_title": "Bench Press (Barbell)",
            "set_type": "normal",
            "weight_kg": 72.5,
            "reps": 6,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-24",
            "workout_title": workouts[1]["title"],
            "exercise_title": "Bench Press (Barbell)",
            "set_type": "normal",
            "weight_kg": 72.5,
            "reps": 6,
            "duration_seconds": None,
        },
        {
            "workout_date": "2026-11-24",
            "workout_title": workouts[1]["title"],
            "exercise_title": "Bench Press (Barbell)",
            "set_type": "normal",
            "weight_kg": 72.5,
            "reps": 6,
            "duration_seconds": None,
        },
    ]

    workouts_md = format_week_workouts(workouts)
    assert "Lunes 23/11 — Lunes 23/11" not in workouts_md
    assert "Martes 24/11 — Martes 24/11" not in workouts_md

    comparison = format_plan_vs_actual(planned, workouts, sets, monday)
    assert comparison is not None
    assert (
        "❌ **No realizada:** Jueves 26/11 — Plio, isométrico, potencia y tracciones" in comparison
    )
    assert "Cargada Colgante (2+1 reps frente a 4 planificadas)" in comparison
    assert "Press Pierna Gym 80 Unilateral (4 reps frente a 8 planificadas)" in comparison
    assert "Extensión De Cuádriceps Unilateral (Isométrico) (20 kg frente a 35 kg)" in comparison
    assert "Sentadilla" not in comparison and "Press de Banca" not in comparison

    # Sesiones de sábado/domingo el viernes salen como «Pendiente», no «No realizada», y dos
    # rutinas con el mismo título base no se roban el entreno de otro día
    same_title = [
        {"id": "1", "title": "Lunes 23/11 — Fuerza", "folder_id": 1, "exercises": []},
        {"id": "2", "title": "Jueves 26/11 — Fuerza", "folder_id": 1, "exercises": []},
        {"id": "3", "title": "Sábado 28/11 — Movilidad", "folder_id": 1, "exercises": []},
    ]
    only_thursday = [{"workout_date": "2026-11-26", "title": "Jueves 26/11 — Fuerza"}]
    comp2 = format_plan_vs_actual(same_title, only_thursday, [], monday, today=date(2026, 11, 27))
    assert comp2 is not None
    assert "✅ **Completada según plan:** Jueves 26/11 — Fuerza" in comp2
    assert "❌ **No realizada:** Lunes 23/11 — Fuerza" in comp2
    assert "⏳ **Pendiente:** Sábado 28/11 — Movilidad" in comp2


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
    mcp.get_tools.return_value = []
    mcp.call_tool = AsyncMock(return_value="Error obteniendo carpetas de Hevy: timeout")
    mock_app.bot_data["mcp_manager"] = _wire_mcp(mcp)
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
    assert planner.run_and_deliver.await_args.kwargs.get("skip_sync") is True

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

    # Si `hevy_sync_incremental` está disponible en MCP, el domingo sincroniza antes de leer SQL
    sync_mcp = _briefing_manager("hevy_sync_incremental")
    mock_app.bot_data["mcp_manager"] = sync_mcp
    await _ingest_days(settings.database_path, {"date": "2026-11-22", "steps": 9000})
    await engine.generate_weekly_review("123456789", title=job.title, now=sunday)
    sync_mcp.call_tool.assert_awaited_once_with("hevy_sync_incremental", {})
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
    return _wire_mcp(manager)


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
    return _wire_mcp(manager)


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

    assert await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning) == []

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
    assert await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning.replace(hour=11)) == []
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
    _wire_mcp(manager)
    mock_app.bot_data["mcp_manager"] = manager
    # Un estado ilegible de otro día no rompe la revisión
    await set_state(settings.database_path, "termo_skipped_showers", "no es json")
    engine = ProactivityEngine(mock_app, settings)
    morning = datetime(2026, 11, 16, 7, 45, tzinfo=TZ)

    await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning)
    state = json.loads(await get_state(settings.database_path, "termo_skipped_showers"))
    assert state["showers"] == ["19:00"]
    # Ya consta que hoy se quitó una: a las 11:45 no se vuelve a tocar
    manager.call_tool.reset_mock()
    await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning.replace(hour=11))
    manager.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_termo_showers_does_nothing_without_a_timed_training(mock_app, settings, caplog):
    settings.termo_skip_shower_keywords = "voley,gimnasio"
    morning = datetime(2026, 11, 16, 7, 45, tzinfo=TZ)
    birthday = [{"summary": "Pedro Voley - Cumpleaños", "start": "2026-11-16", "end": "2026-11-17"}]
    manager = _showers_manager(birthday)
    mock_app.bot_data["mcp_manager"] = manager
    engine = ProactivityEngine(mock_app, settings)

    await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning)
    assert [c.args[0] for c in manager.call_tool.await_args_list] == ["gcal_list_events"]

    # Si el termo no confirma, no se guarda nada y se reintenta en la siguiente revisión
    training = [{"summary": "Entreno vóley", "start": "2026-11-16T17:00:00+01:00"}]
    error = json.dumps({"error": "Ducha secreta 22:30 no configurada"})
    mock_app.bot_data["mcp_manager"] = _showers_manager(training, termo_reply=error)
    with caplog.at_level("WARNING"):
        await engine.run_watcher(TERMO_SHOWERS_WATCHER, now=morning)
    assert await get_state(settings.database_path, "termo_skipped_showers") is None
    assert (
        "MCPToolError" in caplog.text
        and "secreta" not in caplog.text
        and "vóley" not in caplog.text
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
        await ProactivityEngine(mock_app, settings).run_watcher(TERMO_SHOWERS_WATCHER, now=morning)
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

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []

    mock_app.bot.send_message.assert_awaited_once()
    assert "saldo prepagado" in mock_app.bot.send_message.await_args.kwargs["text"]


def _termo_manager(*responses):
    """MCPManager falso con la herramienta termo_estado de wiz-termo-pvpc."""
    manager = MagicMock()
    tool = MagicMock()
    tool.name = "termo_estado"
    manager.get_tools.return_value = [tool]
    manager.call_tool = AsyncMock(side_effect=list(responses))
    return _wire_mcp(manager)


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


def _due_dates_memory(tmp_path, *lines):
    """Memoria con un VENCIMIENTOS.md de prueba en un vault temporal."""
    vault = tmp_path / "vault"
    (vault / "Alfred").mkdir(parents=True, exist_ok=True)
    (vault / "Alfred" / "VENCIMIENTOS.md").write_text("# Vencimientos\n\n" + "\n".join(lines))
    return LongTermMemory(vault, "Alfred")


@pytest.mark.asyncio
async def test_due_dates_done_button_stops_the_notices(mock_app, settings, tmp_path):
    memory = _due_dates_memory(tmp_path, "- 2026-11-20 | Tarjeta de residentes")
    engine = ProactivityEngine(mock_app, settings, long_term_memory=memory)

    await engine.run_watcher(DUE_DATES_WATCHER, now=datetime(2026, 11, 13, 10, 0, tzinfo=TZ))
    button = mock_app.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    token = button.callback_data.split(":", 1)[1]

    assert await engine.mark_due_done("no-existe") is False
    assert await engine.mark_due_done(token) is True
    for day in (19, 20, 21):
        assert (
            await engine.run_watcher(
                DUE_DATES_WATCHER, now=datetime(2026, 11, day, 10, 0, tzinfo=TZ)
            )
            == []
        )
    mock_app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_pc_incidents_reads_active_state_and_returns_none_when_disabled(mock_app, settings):
    engine = ProactivityEngine(mock_app, settings)
    assert await engine.pc_incidents() == []

    await set_state(
        settings.database_path,
        PC_WATCH_STATE_KEY,
        json.dumps({"active": {"d1": "Disco /mnt/x", "u1": "a.service"}, "pending": {}}),
    )
    assert await engine.pc_incidents() == ["Disco /mnt/x", "a.service"]

    settings.pc_watch_interval_minutes = 0
    off = ProactivityEngine(mock_app, settings)
    assert await off.pc_incidents() is None
    await off.start()
    assert off.scheduler.get_job("pc_watch") is None
    off.stop()


@pytest.mark.asyncio
async def test_failed_delivery_retries_and_is_not_recorded_in_history(mock_app, settings):
    """Si Telegram falla, la tarea se reintenta y no queda en el historial como enviada."""
    engine = ProactivityEngine(mock_app, settings)
    engine.scheduler.start()
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.run_background_task = AsyncMock(return_value="Resumen del día")
    orchestrator.record_proactive_message.reset_mock()
    job = await engine.create_job("Tarea", "0 8 * * *", prompt="haz algo")
    mock_app.bot.send_message = AsyncMock(side_effect=RuntimeError("sin red"))

    assert await engine._run_job(job.id) is None

    orchestrator.record_proactive_message.assert_not_awaited()
    assert engine.scheduler.get_job(f"job:{job.id}:retry") is not None

    mock_app.bot.send_message = AsyncMock()
    assert await engine._run_job(job.id, attempt=1) == "Resumen del día"
    orchestrator.record_proactive_message.assert_awaited_once()
    engine.stop()


# --- Puente Gmail → #archivar desde el heartbeat (ADR-041) ---

GMAIL_HEX_ID = "18c0ffee00aa11bb"


def _attachment_mcp(listing=None, error=None):
    mcp = MagicMock()
    mcp.has_tool = MagicMock(side_effect=lambda name: name == "gmail_list_attachments")
    mcp.call_json = AsyncMock(side_effect=error, return_value=listing)
    return mcp


def _heartbeat_with_attachment(mock_app):
    msg = {
        "id": GMAIL_HEX_ID,
        "thread_id": "t1",
        "from": "Compañía de ejemplo <facturas@empresa.example>",
        "subject": "Tu factura",
        "date": "2026-12-20",
        "snippet": "Adjuntamos la factura",
    }
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.collect_tool_results = AsyncMock(return_value=[_gmail_unread_result(msg)])
    orchestrator.run_background_task = AsyncMock(
        return_value=json.dumps({"notificar": [{"id": GMAIL_HEX_ID, "motivo": "Factura nueva"}]})
    )


@pytest.mark.asyncio
async def test_heartbeat_offers_archive_buttons_for_attachments(mock_app, settings):
    _heartbeat_with_attachment(mock_app)
    mcp = _attachment_mcp(
        {
            "attachments": [
                {"part_id": "1", "filename": "factura.pdf", "size": 2048},
                {"part_id": "2", "filename": "logo.gif", "size": 100},
                {"part_id": "3", "filename": "enorme.pdf", "size": 30 * 1024 * 1024},
            ]
        }
    )
    mock_app.bot_data["mcp_manager"] = mcp
    engine = ProactivityEngine(mock_app, settings)

    sent = await engine.run_watcher(HEARTBEAT_WATCHER)
    assert len(sent) == 1
    mcp.call_json.assert_awaited_once_with("gmail_list_attachments", {"message_id": GMAIL_HEX_ID})
    markup = mock_app.bot.send_message.call_args.kwargs["reply_markup"]
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert [b.callback_data for b in buttons] == [f"gmatt:{GMAIL_HEX_ID}:1"]
    assert "factura.pdf" in buttons[0].text


@pytest.mark.asyncio
async def test_heartbeat_alert_goes_out_without_buttons_if_listing_fails(mock_app, settings):
    _heartbeat_with_attachment(mock_app)
    mock_app.bot_data["mcp_manager"] = _attachment_mcp(error=RuntimeError("sin Gmail"))
    engine = ProactivityEngine(mock_app, settings)

    sent = await engine.run_watcher(HEARTBEAT_WATCHER)
    assert len(sent) == 1
    assert mock_app.bot.send_message.call_args.kwargs.get("reply_markup") is None


@pytest.mark.asyncio
async def test_heartbeat_does_not_list_attachments_when_nothing_is_notified(mock_app, settings):
    _heartbeat_with_attachment(mock_app)
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.run_background_task = AsyncMock(return_value=json.dumps({"notificar": []}))
    mcp = _attachment_mcp({"attachments": []})
    mock_app.bot_data["mcp_manager"] = mcp
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_watcher(HEARTBEAT_WATCHER) == []
    mcp.call_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_proactive_markdown_puts_buttons_on_the_last_chunk(mock_app, settings):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    engine = ProactivityEngine(mock_app, settings)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Uno", callback_data="x")]])
    text = ("línea larga de prueba " * 20 + "\n") * 40
    assert await engine._send_proactive_message(123, text, reply_markup=markup)
    calls = mock_app.bot.send_message.call_args_list
    assert len(calls) > 1
    assert all(c.kwargs["reply_markup"] is None for c in calls[:-1])
    assert calls[-1].kwargs["reply_markup"] is markup
