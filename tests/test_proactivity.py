"""Tests para el motor de proactividad: tareas persistentes, recordatorios, heartbeat y Hevy."""

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode

from alfred.config import Settings
from alfred.memory.db import get_state, init_db
from alfred.memory.schedules import add_job, get_job, list_jobs
from alfred.proactivity.engine import (
    BRIEFING_SOURCES,
    BRIEFING_TOOLS,
    HEARTBEAT_SOURCES,
    HEARTBEAT_TOOLS,
    ProactivityEngine,
    is_quiet_time,
    parse_when,
)

TZ = ZoneInfo("Europe/Madrid")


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
    orchestrator.run_background_task = AsyncMock(return_value="**Buenos días**, su briefing.")
    orchestrator.record_proactive_message = AsyncMock()
    orchestrator.collect_tool_context = AsyncMock(return_value="Reunión con el banco a las 10:00")
    orchestrator.external_block = MagicMock(side_effect=lambda source, text: f"[{source}] {text}")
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
    assert keys == {"morning_briefing", "weekly_finance", "weekly_review"}

    scheduler_ids = {j.id for j in engine.scheduler.get_jobs()}
    assert "heartbeat" in scheduler_ids
    assert "hevy_watcher" in scheduler_ids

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
    engine = ProactivityEngine(mock_app, settings)
    await engine._seed_system_jobs()
    briefing = next(
        j for j in await list_jobs(settings.database_path) if j.system_key == "morning_briefing"
    )

    text = await engine._run_job(briefing.id)

    assert text == "**Buenos días**, su briefing."
    orchestrator = mock_app.bot_data["orchestrator"]
    # Datos precargados sin LLM: una sola petición y con pocas herramientas
    orchestrator.collect_tool_context.assert_awaited_once_with(BRIEFING_SOURCES)
    prompt = orchestrator.run_background_task.call_args.args[0]
    assert "Reunión con el banco a las 10:00" in prompt
    assert "[vault_inbox]" in prompt
    kwargs = orchestrator.run_background_task.call_args.kwargs
    assert kwargs["deliver_session_id"] == "123456789"
    assert kwargs["title"] == "Morning Briefing"
    assert kwargs["include_tools"] == BRIEFING_TOOLS
    call_kwargs = mock_app.bot.send_message.call_args.kwargs
    assert call_kwargs["chat_id"] == 123456789
    assert "<b>Buenos días</b>" in call_kwargs["text"]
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


@pytest.mark.asyncio
async def test_heartbeat_sends_and_remembers_recent(mock_app, settings):
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(
        return_value="Tienes reunión en 30 min."
    )
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() == "Tienes reunión en 30 min."
    orchestrator = mock_app.bot_data["orchestrator"]
    assert orchestrator.run_background_task.call_args.kwargs["light"] is True
    # Solo unas pocas lecturas: el catálogo completo multiplicaría los tokens de cada latido
    assert orchestrator.run_background_task.call_args.kwargs["include_tools"] == HEARTBEAT_TOOLS
    # Los datos se consultan siempre sin LLM y llegan en el prompt
    orchestrator.collect_tool_context.assert_awaited_once_with(HEARTBEAT_SOURCES)
    assert "Reunión con el banco a las 10:00" in orchestrator.run_background_task.call_args.args[0]
    mock_app.bot.send_message.assert_awaited_once()
    recent = json.loads(await get_state(settings.database_path, "heartbeat_recent") or "[]")
    assert len(recent) == 1 and "reunión" in recent[0]

    # El siguiente latido recibe el aviso previo para no repetirlo
    await engine.run_heartbeat()
    prompt = mock_app.bot_data["orchestrator"].run_background_task.call_args.args[0]
    assert "reunión en 30 min" in prompt


@pytest.mark.asyncio
async def test_heartbeat_respects_quiet_hours(mock_app, settings):
    settings.quiet_hours_start = "00:00"
    settings.quiet_hours_end = "23:59"
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    mock_app.bot_data["orchestrator"].collect_tool_context.assert_not_called()
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()


@pytest.mark.asyncio
async def test_hevy_watcher_without_new_workouts_skips_llm(mock_app, settings):
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value=json.dumps({"has_new_workouts": False}))
    mock_app.bot_data["mcp_manager"] = mcp
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_hevy_watcher() is None
    mcp.call_tool.assert_awaited_once_with("hevy_check_new_workouts", {"limit": 5})
    mock_app.bot_data["orchestrator"].run_background_task.assert_not_called()
    mock_app.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_hevy_watcher_notifies_once_per_workout(mock_app, settings):
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    payload = {
        "has_new_workouts": True,
        "new_workouts": [
            {"title": "Pierna", "date": today, "start_time": f"{today} 19:00:00"},
            {"title": "Antiguo", "date": "2020-01-01", "start_time": "2020-01-01 10:00:00"},
        ],
    }
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value=json.dumps(payload))
    mock_app.bot_data["mcp_manager"] = mcp
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(
        return_value="¡Enhorabuena! Nuevo PR en sentadilla."
    )
    engine = ProactivityEngine(mock_app, settings)

    await engine.run_hevy_watcher()
    prompt = mock_app.bot_data["orchestrator"].run_background_task.call_args.args[0]
    assert "Pierna" in prompt and "Antiguo" not in prompt
    assert mock_app.bot.send_message.await_count == 1

    # El mismo entreno no se vuelve a notificar (estado persistido en SQLite)
    await ProactivityEngine(mock_app, settings).run_hevy_watcher()
    assert mock_app.bot.send_message.await_count == 1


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
    mock_app.bot_data["orchestrator"].run_background_task = AsyncMock(side_effect=error)
    engine = ProactivityEngine(mock_app, settings)

    assert await engine.run_heartbeat() is None
    assert await engine.run_heartbeat() is None

    mock_app.bot.send_message.assert_awaited_once()
    assert "saldo prepagado" in mock_app.bot.send_message.await_args.kwargs["text"]
