"""Tests para el motor de proactividad y tareas autónomas (Fase 4)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.constants import ParseMode

from alfred.agent.loop import ProcessResult
from alfred.proactivity.engine import TIMEZONE_MADRID, ProactivityEngine


@pytest.fixture
def mock_app():
    app = MagicMock()
    app.bot = MagicMock()
    app.bot.send_message = AsyncMock()
    app.bot_data = {
        "allowed_user_id": 123456789,
        "alfred_tone": "jarvis",
        "is_sleeping": False,
        "orchestrator": MagicMock(),
    }
    return app


@pytest.mark.asyncio
async def test_proactivity_engine_lifecycle_and_next_run(mock_app):
    """Verifica el arranque, registro de jobs y parada limpia del scheduler."""
    engine = ProactivityEngine(mock_app)
    engine.start()

    # Comprobar que los 4 jobs de la Fase 4 están registrados
    jobs = {job.id for job in engine.scheduler.get_jobs()}
    assert "morning_briefing" in jobs
    assert "evening_review" in jobs
    assert "hevy_watcher" in jobs
    assert "weekly_finance" in jobs

    # Comprobar próxima ejecución del Morning Briefing (08:00 en Madrid)
    next_run = engine.get_next_run("morning_briefing")
    assert next_run is not None
    assert next_run.hour == 8
    assert next_run.minute == 0
    assert next_run.tzinfo == TIMEZONE_MADRID

    engine.stop()
    import asyncio

    await asyncio.sleep(0)
    assert not engine.scheduler.running


@pytest.mark.asyncio
async def test_run_morning_briefing_success(mock_app):
    """Verifica que el Morning Briefing invoca al orquestador y despacha el mensaje a Telegram."""
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.process_user_message = AsyncMock(
        return_value=ProcessResult(text="**Buenos días**, aquí está su briefing.")
    )

    engine = ProactivityEngine(mock_app)
    result_text = await engine.run_morning_briefing()

    assert result_text == "**Buenos días**, aquí está su briefing."
    orchestrator.process_user_message.assert_awaited_once()
    assert "Morning Briefing" in orchestrator.process_user_message.call_args.kwargs["text"]
    assert orchestrator.process_user_message.call_args.kwargs["session_id"] == "morning_briefing"

    # Verificación de envío a Telegram
    mock_app.bot.send_message.assert_awaited_once()
    call_kwargs = mock_app.bot.send_message.call_args.kwargs
    assert call_kwargs["chat_id"] == 123456789
    assert "<b>Buenos días</b>" in call_kwargs["text"]
    assert call_kwargs["parse_mode"] == ParseMode.HTML


@pytest.mark.asyncio
async def test_run_morning_briefing_skips_when_sleeping(mock_app):
    """Verifica que si Alfred está en modo hibernación, no envía el briefing proactivo."""
    mock_app.bot_data["is_sleeping"] = True
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.process_user_message = AsyncMock()

    engine = ProactivityEngine(mock_app)
    result_text = await engine.run_morning_briefing()

    assert result_text is None
    orchestrator.process_user_message.assert_not_called()
    mock_app.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_run_evening_review_success(mock_app):
    """Verifica la generación y despacho del Evening Review."""
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.process_user_message = AsyncMock(
        return_value=ProcessResult(text="Buenas noches. Mañana primera reunión a las 09:30.")
    )

    engine = ProactivityEngine(mock_app)
    result_text = await engine.run_evening_review()

    assert result_text is not None
    orchestrator.process_user_message.assert_awaited_once()
    assert "Evening Review" in orchestrator.process_user_message.call_args.kwargs["text"]
    mock_app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_hevy_watcher_silent_when_no_workout(mock_app):
    """Verifica que el vigilante de Hevy no envía mensajes si no hay entreno hoy."""
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.process_user_message = AsyncMock(return_value=ProcessResult(text="NO_WORKOUT"))

    engine = ProactivityEngine(mock_app)
    await engine.run_hevy_watcher()

    orchestrator.process_user_message.assert_awaited_once()
    mock_app.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_run_hevy_watcher_notifies_and_deduplicates(mock_app):
    """Verifica que si hay entreno se notifica una vez y no se repite el mismo día."""
    orchestrator = mock_app.bot_data["orchestrator"]
    orchestrator.process_user_message = AsyncMock(
        return_value=ProcessResult(text="¡Enhorabuena por el entreno de hoy! Nuevo PR en banca.")
    )

    engine = ProactivityEngine(mock_app)
    await engine.run_hevy_watcher()

    assert mock_app.bot.send_message.await_count == 1

    # Segunda comprobación el mismo día: debe omitirse silenciosamente
    await engine.run_hevy_watcher()
    assert mock_app.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_briefing_command_manual_execution():
    """Verifica la ejecución manual del comando /briefing desde Telegram."""
    from alfred.gateway.handlers import briefing_command

    update = MagicMock()
    msg = MagicMock()
    status_msg = MagicMock()
    status_msg.delete = AsyncMock()
    msg.reply_text = AsyncMock(return_value=status_msg)
    update.effective_message = msg

    context = MagicMock()
    context.bot_data = {
        "alfred_tone": "jarvis",
        "orchestrator": MagicMock(),
    }
    context.bot_data["orchestrator"].process_user_message = AsyncMock(
        return_value=ProcessResult(text="Briefing manual generado.")
    )

    await briefing_command(update, context)

    context.bot_data["orchestrator"].process_user_message.assert_awaited_once()
    assert msg.reply_text.call_count >= 2
