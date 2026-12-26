"""Tests para los handlers de comandos básicos."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode

from alfred.gateway.handlers import (
    describe_health_age,
    format_uptime,
    ping_command,
    start_command,
    status_command,
)
from alfred.system.obsidian import is_obsidian_running


def test_format_uptime():
    """Verifica la conversión de segundos a texto legible."""
    assert format_uptime(45) == "45s"
    assert format_uptime(125) == "2m 5s"
    assert format_uptime(3665) == "1h 1m 5s"
    assert format_uptime(90061) == "1d 1h 1m 1s"


def test_check_port_open_invalid():
    """Un puerto local cerrado debe retornar False rápidamente sin colgarse."""
    assert is_obsidian_running(port=59999, timeout=0.1) is False


@pytest.mark.asyncio
async def test_start_command():
    """El comando /start responde con el mensaje de bienvenida y formato HTML."""
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await start_command(update, context)

    update.message.reply_text.assert_called_once()
    args, kwargs = update.message.reply_text.call_args
    assert "Alfred" in args[0]
    assert "/tone" in args[0]
    for command in ("/briefing", "/reminders", "/nota", "/leer"):
        assert command in args[0]
    assert kwargs.get("parse_mode") == ParseMode.HTML


@pytest.mark.asyncio
async def test_ping_command():
    """El comando /ping responde con Pong y cálculo de latencia."""
    update = MagicMock()
    update.message.date = datetime.now(timezone.utc)
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await ping_command(update, context)

    update.message.reply_text.assert_called_once()
    args, kwargs = update.message.reply_text.call_args
    assert "Pong" in args[0]
    assert kwargs.get("parse_mode") == ParseMode.HTML


@pytest.mark.asyncio
async def test_status_command():
    """El comando /status responde con métricas del daemon y del sistema."""
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {"obsidian_host": "127.0.0.1", "obsidian_port": 27124}

    await status_command(update, context)

    update.message.reply_text.assert_called_once()
    args, kwargs = update.message.reply_text.call_args
    assert "Estado del Sistema" in args[0]
    assert "Memoria del daemon" in args[0]
    assert "Obsidian" in args[0]
    assert "PC:" not in args[0]  # Sin motor proactivo no hay vigilante del PC
    assert kwargs.get("parse_mode") == ParseMode.HTML


def test_describe_health_age():
    now = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)

    assert describe_health_age(None, now) == "⏳ Sin datos todavía"
    assert describe_health_age("basura", now) == "⏳ Sin datos todavía"
    assert describe_health_age("2026-11-14T11:35:00+00:00", now) == (
        "✅ Últimos datos del reloj hace 25 min"
    )
    assert describe_health_age("2026-11-14T04:00:00+00:00", now) == (
        "✅ Últimos datos del reloj hace 8 h"
    )
    # Más de 36 h sin datos: algo falla en el móvil o en la red
    assert describe_health_age("2026-11-12T12:00:00+00:00", now) == (
        "⚠️ Últimos datos del reloj hace 2 días"
    )


@pytest.mark.asyncio
async def test_status_command_shows_health_line_only_with_the_receiver(tmp_path):
    from alfred.health.store import HEALTH_STATE_KEY
    from alfred.memory.db import init_db, set_state

    db_path = tmp_path / "t.db"
    await init_db(db_path)
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {"db_path": db_path, "health_receiver": None}

    await status_command(update, context)
    assert "Salud:" not in update.message.reply_text.call_args[0][0]

    context.bot_data["health_receiver"] = MagicMock()
    await set_state(db_path, HEALTH_STATE_KEY, datetime.now(timezone.utc).isoformat())
    await status_command(update, context)
    assert (
        "• <b>Salud:</b> ✅ Últimos datos del reloj hace 0 min"
        in (update.message.reply_text.call_args[0][0])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "incidents, expected",
    [
        ([], "• <b>PC:</b> ✅ Sin incidencias"),
        (["Disco /mnt/x", "a<b>.service"], "• <b>PC:</b> ⚠️ Disco /mnt/x; a&lt;b&gt;.service"),
        (None, None),  # Vigilante apagado: la línea no aparece
    ],
)
async def test_status_command_shows_open_pc_incidents(incidents, expected):
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    engine = MagicMock()
    engine.upcoming.return_value = []
    engine.pc_incidents = AsyncMock(return_value=incidents)
    context = MagicMock()
    context.bot_data = {"proactivity_engine": engine}

    await status_command(update, context)

    text = update.message.reply_text.call_args[0][0]
    if expected is None:
        assert "PC:" not in text
    else:
        assert text.endswith(expected)


@pytest.mark.asyncio
async def test_sleep_and_wake_commands():
    """Verifica la activación y desactivación del modo hibernación."""
    from alfred.gateway.handlers import sleep_command, wake_command

    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {}

    # 1. Poner a dormir
    await sleep_command(update, context)
    assert context.bot_data.get("is_sleeping") is True
    args, _ = update.message.reply_text.call_args
    assert "Modo Hibernación activado" in args[0]

    # 2. Re-dormir informa que ya está en reposo
    update.message.reply_text.reset_mock()
    await sleep_command(update, context)
    args, _ = update.message.reply_text.call_args
    assert "ya se encuentra en modo hibernación" in args[0]

    # 3. Despertar con /wake
    update.message.reply_text.reset_mock()
    await wake_command(update, context)
    assert context.bot_data.get("is_sleeping") is False
    args, _ = update.message.reply_text.call_args
    assert "¡A sus órdenes!" in args[0]


@pytest.mark.asyncio
async def test_tone_command():
    """Verifica la consulta y cambio dinámico de tono con el comando /tone."""
    from alfred.gateway.handlers import tone_command

    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {"alfred_tone": "jarvis"}

    # 1. Consulta sin argumentos
    context.args = []
    await tone_command(update, context)
    args, _ = update.message.reply_text.call_args
    assert "Tono actual:" in args[0]
    assert "jarvis" in args[0]
    assert "cercano" in args[0]

    # 2. Cambio a tono válido
    update.message.reply_text.reset_mock()
    context.args = ["cercano"]
    await tone_command(update, context)
    assert context.bot_data["alfred_tone"] == "cercano"
    args, _ = update.message.reply_text.call_args
    assert "Tono actualizado:" in args[0]
    assert "cercano" in args[0]

    # 3. Intento con tono inválido
    update.message.reply_text.reset_mock()
    context.args = ["inventado"]
    await tone_command(update, context)
    assert context.bot_data["alfred_tone"] == "cercano"  # No cambia
    args, _ = update.message.reply_text.call_args
    assert "Tono no reconocido" in args[0]


@pytest.mark.asyncio
async def test_shutdown_command_and_cancel():
    """Verifica que /shutdown pida confirmación y que el botón cancelar funcione."""
    from alfred.gateway.handlers import callback_query_handler, shutdown_command

    # 1. Comando /shutdown
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await shutdown_command(update, context)
    update.message.reply_text.assert_called_once()
    args, kwargs = update.message.reply_text.call_args
    assert "Confirmación de Apagado Total" in args[0]
    assert kwargs.get("reply_markup") is not None

    # 2. Callback de cancelar
    cb_update = MagicMock()
    cb_update.callback_query.data = "sys_shutdown:cancel"
    cb_update.callback_query.answer = AsyncMock()
    cb_update.callback_query.edit_message_text = AsyncMock()

    await callback_query_handler(cb_update, context)
    cb_update.callback_query.edit_message_text.assert_called_once()
    args, _ = cb_update.callback_query.edit_message_text.call_args
    assert "Apagado cancelado" in args[0]


@pytest.mark.asyncio
async def test_shutdown_confirm_exits_with_its_own_code(monkeypatch):
    """/shutdown sale con SHUTDOWN_EXIT_CODE para que systemd no lo relance; un cierre de
    earlyoom o un fallo sale con otro código y sí se relanza (ADR-026)."""
    from alfred.gateway import callbacks, handlers

    exit_mock = AsyncMock()
    monkeypatch.setattr(callbacks, "_graceful_exit", exit_mock)  # sin SIGINT real en el test
    context = MagicMock()
    context.application.bot_data = {}
    update = MagicMock()
    update.callback_query.data = "sys_shutdown:confirm"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()

    assert handlers.shutdown_exit_code(context.application.bot_data) is None
    await handlers.callback_query_handler(update, context)
    await asyncio.sleep(0)

    assert handlers.shutdown_exit_code(context.application.bot_data) == 3
    exit_mock.assert_awaited_once_with(context.application)


@pytest.mark.asyncio
async def test_voice_message_handler_no_transcription_reply():
    """Verifica que al recibir una nota de voz se responda directamente sin enviar la transcripción previa."""
    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import voice_message_handler

    update = MagicMock()
    update.message.voice = MagicMock()
    file_mock = MagicMock()
    file_mock.download_to_drive = AsyncMock()
    update.message.voice.get_file = AsyncMock(return_value=file_mock)
    update.message.reply_text = AsyncMock()
    update.effective_message = update.message
    update.effective_chat.id = 12345
    update.effective_user.id = 12345

    context = MagicMock()
    transcriber = MagicMock()
    transcriber.transcribe = AsyncMock(return_value="Texto de prueba transcrito")
    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock(
        return_value=ProcessResult(text="Respuesta directa del bot")
    )

    context.bot_data = {
        "transcriber": transcriber,
        "orchestrator": orchestrator,
    }
    context.bot.send_chat_action = AsyncMock()

    await voice_message_handler(update, context)

    orchestrator.process_user_message.assert_called_once()
    kwargs = orchestrator.process_user_message.call_args.kwargs
    assert kwargs["text"] == "🎤 [Nota de voz transcrita]: Texto de prueba transcrito"
    assert kwargs["session_id"] == "12345"
    assert kwargs["tone"] is None
    # Debe enviar la respuesta y NUNCA el mensaje previo con la transcripción
    sent_texts = [call.args[0] for call in update.message.reply_text.call_args_list]
    assert any("Respuesta directa del bot" in t for t in sent_texts)
    assert not any('🗣️ <i>"Texto de prueba transcrito"</i>' in t for t in sent_texts)


def test_default_commands_include_tone():
    """Verifica que el catálogo de comandos sincronizados en Telegram incluye /tone."""
    from alfred.gateway.bot import DEFAULT_COMMANDS

    command_names = [cmd.command for cmd in DEFAULT_COMMANDS]
    assert "tone" in command_names
    assert "termo" in command_names
    assert "start" in command_names
    assert "status" in command_names
    assert "shutdown" in command_names


def _text_update(text: str):
    update = MagicMock()
    update.message.text = text
    update.message.reply_text = AsyncMock()
    update.message.set_reaction = AsyncMock()
    update.effective_message = update.message
    update.effective_chat.id = 1
    update.effective_user.id = 7
    return update


@pytest.mark.asyncio
async def test_plus_prefix_captures_without_llm(tmp_path):
    from alfred.gateway.handlers import text_message_handler
    from alfred.vault.capture import VaultWriter

    vault = tmp_path / "vault"
    vault.mkdir()
    writer = VaultWriter(vault, routes={"#idea": "00_Inbox/Ideas.md"})
    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock()
    context = MagicMock()
    context.bot_data = {"vault_writer": writer, "orchestrator": orchestrator}

    update = _text_update("+ comprar pilas")
    await text_message_handler(update, context)
    update.message.set_reaction.assert_awaited_once_with("✍")
    update.message.reply_text.assert_not_called()  # Destino por defecto: solo reacción
    assert "comprar pilas" in (vault / writer.inbox_path()).read_text()

    routed = _text_update("+app de recetas #idea")
    await text_message_handler(routed, context)
    assert "00_Inbox/Ideas.md" in routed.message.reply_text.call_args.args[0]
    orchestrator.process_user_message.assert_not_called()


@pytest.mark.asyncio
async def test_bare_url_becomes_read_later_prompt_with_progress():
    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import text_message_handler

    async def fake_process(**kwargs):
        await kwargs["progress"]("web_browse")
        await kwargs["progress"]("vault_append")
        return ProcessResult(text="Guardado: Título")

    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock(side_effect=fake_process)
    status = MagicMock()
    status.edit_text = AsyncMock()
    status.delete = AsyncMock()
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    context.bot_data = {"orchestrator": orchestrator, "read_later_note": "Leer.md"}

    update = _text_update("https://example.com/post")
    update.message.reply_text = AsyncMock(return_value=status)
    await text_message_handler(update, context)

    sent_text = orchestrator.process_user_message.call_args.kwargs["text"]
    assert "https://example.com/post" in sent_text and "Leer.md" in sent_text
    update.message.set_reaction.assert_awaited_with("👀")
    first_status = update.message.reply_text.call_args_list[0].args[0]
    assert "Leyendo la página web" in first_status
    assert "Guardando en el vault" in status.edit_text.call_args.args[0]
    status.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_photo_is_sent_as_attachment():
    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import photo_message_handler

    photo_file = MagicMock()
    photo_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"jpeg-bytes"))
    update = _text_update("")
    update.message.photo = [MagicMock(), MagicMock()]
    update.message.photo[-1].get_file = AsyncMock(return_value=photo_file)
    update.message.caption = "¿Cuánto gasté?"
    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock(return_value=ProcessResult(text="12,50 €"))
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    context.bot_data = {"orchestrator": orchestrator}

    await photo_message_handler(update, context)

    kwargs = orchestrator.process_user_message.call_args.kwargs
    assert kwargs["text"] == "[📷 Imagen adjunta] ¿Cuánto gasté?"
    assert kwargs["attachments"][0].data == b"jpeg-bytes"
    assert kwargs["attachments"][0].mime_type == "image/jpeg"


@pytest.mark.asyncio
async def test_memory_footer_is_appended():
    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import _deliver_result
    from alfred.llm.types import ToolCall

    update = _text_update("")
    result = ProcessResult(
        text="Perfecto.",
        executed_calls=[ToolCall(id="1", name="memory_add", arguments={"text": "Le gusta el té"})],
    )
    await _deliver_result(update, result)
    assert "📌" in update.message.reply_text.call_args.args[0]
    assert "Le gusta el té" in update.message.reply_text.call_args.args[0]


def _pending_result(text: str):
    from alfred.agent.loop import ProcessResult
    from alfred.llm.types import ToolCall
    from alfred.security.approval import ActionRegistry
    from alfred.security.permissions import PermissionLevel

    action = ActionRegistry().register(
        tool_call=ToolCall(id="1", name="vault_write_note", arguments={"path": "Ideas.md"}),
        permission=PermissionLevel.CONFIRM,
        session_id="7",
        tone="jarvis",
    )
    return ProcessResult(text=text, pending_action=action)


@pytest.mark.asyncio
async def test_approval_card_includes_the_announcement():
    """El texto que anuncia la acción va con la tarjeta, no suelto y aparentemente cortado."""
    from alfred.gateway.handlers import _deliver_result

    update = _text_update("")
    await _deliver_result(update, _pending_result("Guardaré la idea en **Ideas.md**:"))

    update.message.reply_text.assert_awaited_once()
    sent = update.message.reply_text.call_args
    assert sent.args[0].startswith("Guardaré la idea en <b>Ideas.md</b>:")
    assert "vault_write_note" in sent.args[0]
    assert sent.kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_long_announcement_is_sent_before_the_card():
    from alfred.gateway.handlers import MAX_APPROVAL_INTRO_CHARS, _deliver_result

    update = _text_update("")
    await _deliver_result(update, _pending_result("Contexto. " * MAX_APPROVAL_INTRO_CHARS))

    calls = update.message.reply_text.call_args_list
    assert len(calls) > 2
    assert all(c.kwargs.get("reply_markup") is None for c in calls[:-1])
    assert "vault_write_note" in calls[-1].args[0]
    assert calls[-1].kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_reminder_buttons_snooze_and_done():
    from alfred.gateway.handlers import callback_query_handler

    engine = MagicMock()
    new_job = MagicMock(id=9)
    engine.snooze = AsyncMock(return_value=new_job)
    engine.get_next_run.return_value = datetime(2026, 11, 3, 18, 30)

    def _cb(data):
        upd = MagicMock()
        upd.callback_query.data = data
        upd.callback_query.answer = AsyncMock()
        upd.callback_query.edit_message_text = AsyncMock()
        upd.callback_query.message.text = "⏰ Agua"
        upd.callback_query.message.text_html = "⏰ <b>Agua</b>"
        return upd

    context = MagicMock()
    context.bot_data = {"proactivity_engine": engine, "orchestrator": None}

    snooze = _cb("rem_snooze:4:60")
    await callback_query_handler(snooze, context)
    engine.snooze.assert_awaited_once_with(4, 60)
    assert (
        "Pospuesto hasta 03/11 18:30" in snooze.callback_query.edit_message_text.call_args.args[0]
    )

    done = _cb("rem_done:4")
    await callback_query_handler(done, context)
    assert "Hecho" in done.callback_query.edit_message_text.call_args.args[0]

    # Botón «Hecho» de un vencimiento: se marca en el motor y deja de avisarse
    engine.mark_due_done = AsyncMock(side_effect=[True, False])
    due = _cb("due_done:abc123def456")
    await callback_query_handler(due, context)
    engine.mark_due_done.assert_awaited_once_with("abc123def456")
    assert "no avisaré más" in due.callback_query.edit_message_text.call_args.args[0]
    missing = _cb("due_done:000000000000")
    await callback_query_handler(missing, context)
    assert "no encontrado" in missing.callback_query.edit_message_text.call_args.args[0]


@pytest.mark.asyncio
async def test_tone_command_persists(tmp_path):
    from alfred.gateway.handlers import tone_command
    from alfred.memory.db import get_state, init_db

    db = tmp_path / "tone.db"
    await init_db(db)
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = ["mentor"]
    context.bot_data = {"alfred_tone": "jarvis", "db_path": db}

    await tone_command(update, context)
    assert await get_state(db, "tone") == "mentor"


def test_progress_labels():
    from alfred.gateway.handlers import progress_label

    assert progress_label("gmail_list_unread") == "📧 Consultando el correo…"
    assert progress_label("vault_append") == "✍️ Guardando en el vault…"
    assert progress_label("vault_search") == "🔎 Consultando el vault…"
    assert progress_label("desconocida").startswith("⚙️")


@pytest.mark.asyncio
async def test_quota_error_is_reported_without_raw_dump():
    from alfred.gateway.handlers import text_message_handler

    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock(
        side_effect=Exception(
            "429 RESOURCE_EXHAUSTED. {'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}"
        )
    )
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    context.bot_data = {"orchestrator": orchestrator, "timezone": "Europe/Madrid"}
    update = _text_update("¿Qué correos tengo?")
    update.message.reply_text = AsyncMock(return_value=MagicMock(delete=AsyncMock()))

    await text_message_handler(update, context)

    reply = update.message.reply_text.call_args.args[0]
    assert "cuota diaria" in reply and "09:00" in reply
    assert "quotaId" not in reply


def _error_context(error: Exception) -> MagicMock:
    context = MagicMock()
    context.error = error
    context.bot.send_message = AsyncMock()
    context.bot_data = {"allowed_user_id": 123456789}
    return context


async def test_error_handler_logs_network_errors_in_one_line(caplog):
    """Un corte de red del long polling no deja traza ni escribe al usuario."""
    from telegram.error import Conflict, NetworkError, TimedOut

    from alfred.gateway.handlers import error_handler

    for error in (NetworkError("httpx.ConnectError"), TimedOut(), Conflict("otro getUpdates")):
        context = _error_context(error)
        with caplog.at_level("WARNING", logger="alfred.gateway.handlers"):
            await error_handler(None, context)
        context.bot.send_message.assert_not_called()

    assert [r.levelname for r in caplog.records] == ["WARNING"] * 3
    assert all(r.exc_info is None for r in caplog.records)


async def test_error_handler_reports_unexpected_errors_to_the_owner(caplog):
    """Un fallo de código se registra con traza (sin contenido) y se avisa al usuario."""
    from telegram import Update
    from telegram.error import BadRequest

    from alfred.gateway.handlers import error_handler

    update = MagicMock(spec=Update)
    update.effective_chat.id = 123456789
    update.effective_user.id = 123456789
    update.message.text = "texto privado del usuario"

    for error in (ValueError("boom"), BadRequest("Message is not modified")):
        context = _error_context(error)
        with caplog.at_level("ERROR", logger="alfred.gateway.handlers"):
            await error_handler(update, context)
        assert context.bot.send_message.call_args.kwargs["chat_id"] == 123456789

    assert all(r.levelname == "ERROR" and r.exc_info for r in caplog.records)
    assert "texto privado" not in caplog.text

    # Sin update (tarea de fondo) o de otro usuario: solo el registro
    for target in (None, MagicMock(spec=Update, **{"effective_user.id": 999})):
        context = _error_context(ValueError("boom"))
        await error_handler(target, context)
        context.bot.send_message.assert_not_called()

    # Si ni siquiera se puede avisar, no se propaga otro error
    context = _error_context(ValueError("boom"))
    context.bot.send_message.side_effect = RuntimeError("sin red")
    await error_handler(update, context)


def test_error_handler_is_registered(tmp_path):
    from alfred.config import Settings
    from alfred.gateway.bot import create_bot_application
    from alfred.gateway.handlers import error_handler

    settings = Settings(
        telegram_bot_token="123456:fake-token",
        telegram_allowed_user_id=123456789,
        database_path=tmp_path / "t.db",
        vault_path=tmp_path,
    )
    application = create_bot_application(settings)
    assert error_handler in application.error_handlers


def _planner_app(busy=False):
    planner = MagicMock()
    planner.busy = busy
    planner.model_label = "gemini-4-argon"
    planner.run_and_deliver = MagicMock(return_value="corrutina")
    application = MagicMock()
    application.bot_data = {
        "gym_planner": planner,
        "allowed_user_id": 7,
        "timezone": "Europe/Madrid",
    }
    return application, planner


@pytest.mark.asyncio
async def test_rutinas_command_and_tool_launch_the_planner_in_background():
    from alfred.gateway.handlers import routines_command
    from alfred.gym.plan import next_monday
    from alfred.tools.gym import build_gym_tools

    application, planner = _planner_app()
    context = MagicMock()
    context.application = application
    context.args = ["actual", "sin", "pierna", "pesada"]
    update = _text_update("/rutinas actual sin pierna pesada")

    await routines_command(update, context)

    bot, chat_id, monday, instructions = planner.run_and_deliver.call_args.args
    today = datetime.now(ZoneInfo("Europe/Madrid")).date()
    assert monday == today - timedelta(days=today.weekday()) and chat_id == 7
    assert instructions == "sin pierna pesada"
    application.create_task.assert_called_once_with("corrutina")
    assert "en marcha con gemini-4-argon" in update.message.reply_text.call_args.args[0]

    # La herramienta del modelo hace lo mismo y le prohíbe crear rutinas por su cuenta
    (tool,) = build_gym_tools(application)
    reply = await tool.handler({"indicaciones": "más core"})
    assert planner.run_and_deliver.call_args.args[2:] == (next_monday(today), "más core")
    assert "No crees rutinas ni eventos" in reply

    planner.busy = True
    assert "Ya hay una semana" in await tool.handler({})


@pytest.mark.asyncio
async def test_gym_redo_button_replans_that_week():
    from alfred.gateway.handlers import callback_query_handler
    from alfred.gym.planner import REDO_PREFIX

    application, planner = _planner_app()
    context = MagicMock()
    context.application = application
    context.bot_data = application.bot_data
    update = MagicMock()
    update.callback_query.data = f"{REDO_PREFIX}2026-11-23"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    update.callback_query.message.text = "Semana"
    update.callback_query.message.text_html = "<b>Semana</b>"

    await callback_query_handler(update, context)

    assert planner.run_and_deliver.call_args.args[1:] == (7, date(2026, 11, 23))
    assert "Rehaciendo" in update.callback_query.edit_message_text.call_args.args[0]

    planner.busy = True
    planner.run_and_deliver.reset_mock()
    await callback_query_handler(update, context)
    planner.run_and_deliver.assert_not_called()
    assert "Ya estoy planificando" in update.callback_query.edit_message_text.call_args.args[0]


def test_termo_status_formatting_and_arg_parsing():
    from alfred.gateway.termo import (
        build_termo_keyboard,
        format_termo_status,
        parse_termo_args,
    )

    tz = ZoneInfo("Europe/Madrid")
    now = datetime(2026, 11, 22, 18, 0, tzinfo=tz)

    status = {
        "ahora": "2026-11-22T18:00:00+01:00",
        "modo": "auto",
        "modo_hasta": None,
        "enchufe": {"responde": True, "encendido": False},
        "motivo": "Fuera de ventana",
        "ventanas": [
            {
                "tramo": "ducha 08:30",
                "inicio": "2026-11-23T04:00:00+01:00",
                "fin": "2026-11-23T06:00:00+01:00",
            }
        ],
        "incidencias_abiertas": [],
    }
    plan = {
        "dias": [
            {
                "fecha": "2026-11-22",
                "duchas": [
                    {"hora": "08:30", "omitida": False},
                    {"hora": "21:00", "omitida": True},
                ],
            }
        ]
    }
    card = format_termo_status(status, plan, tz, now=now)
    assert "🔄 <b>auto</b>" in card
    assert "⚪ Apagado" in card
    assert "04:00–06:00" in card and "mañana" in card
    assert "<code>08:30</code>" in card and "<s>21:00</s> (omitida)" in card

    # Argumentos
    assert parse_termo_args([], now, tz) == (None, None, False)
    assert parse_termo_args(["auto"], now, tz) == ({"modo": "auto"}, None, False)
    assert parse_termo_args(["boost"], now, tz) == ({"modo": "boost", "minutos": 120}, None, False)
    assert parse_termo_args(["boost", "1h"], now, tz) == (
        {"modo": "boost", "minutos": 60},
        None,
        False,
    )
    assert parse_termo_args(["boost", "5"], now, tz)[1] is not None
    # off exige fecha de fin
    assert parse_termo_args(["off"], now, tz)[1] is not None
    off_args, off_err, needs_confirm = parse_termo_args(["off", "hoy"], now, tz)
    assert off_err is None and needs_confirm is True
    assert off_args == {"modo": "off", "hasta": "2026-11-23T00:00+01:00"}

    # Teclado: <22h incluye Off hoy; >=22h lo oculta
    kb_day = build_termo_keyboard(now, tz)
    labels_day = [btn.text for row in kb_day.inline_keyboard for btn in row]
    assert "⛔ Off hoy" in labels_day and "⛔ Off 24h" in labels_day

    kb_late = build_termo_keyboard(datetime(2026, 11, 22, 22, 30, tzinfo=tz), tz)
    labels_late = [btn.text for row in kb_late.inline_keyboard for btn in row]
    assert "⛔ Off hoy" not in labels_late and "⛔ Off 24h" in labels_late


@pytest.mark.asyncio
async def test_termo_command_and_callbacks_work_without_llm():
    import json

    from alfred.gateway.handlers import callback_query_handler, termo_command
    from alfred.gateway.termo import TERMO_ASK_PREFIX, TERMO_CMD_PREFIX, TERMO_OFF_OK_PREFIX

    status_json = json.dumps(
        {
            "ahora": "2026-11-22T18:00:00+01:00",
            "modo": "auto",
            "modo_hasta": None,
            "enchufe": {"responde": True, "encendido": False},
            "motivo": "Fuera de ventana",
            "ventanas": [],
            "incidencias_abiertas": [],
        }
    )
    plan_json = json.dumps({"dias": []})

    async def fake_call_tool(name, args):
        if name == "termo_estado":
            return status_json
        if name == "termo_plan":
            return plan_json
        if name == "termo_modo":
            return json.dumps(
                {
                    "modo": args["modo"],
                    "hasta": args.get("hasta"),
                    "enchufe_encendido": args["modo"] == "boost",
                }
            )
        raise AssertionError(f"Tool inesperada: {name}")

    from alfred.mcp.client import parse_mcp_json

    mcp = MagicMock()
    mcp.call_tool = AsyncMock(side_effect=fake_call_tool)

    async def _call_json(name, args=None):
        return parse_mcp_json(name, await mcp.call_tool(name, dict(args or {})))

    mcp.call_json = AsyncMock(side_effect=_call_json)
    orchestrator = MagicMock()
    orchestrator.record_exchange = AsyncMock()
    orchestrator.process_user_message = AsyncMock()

    context = MagicMock()
    context.bot_data = {
        "mcp_manager": mcp,
        "orchestrator": orchestrator,
        "timezone": "Europe/Madrid",
    }

    # 1) /termo sin argumentos → tarjeta de estado + teclado
    context.args = []
    update = _text_update("/termo")
    await termo_command(update, context)
    sent = update.message.reply_text.await_args
    assert "🚿 <b>Termo</b>" in sent.args[0]
    assert sent.kwargs["reply_markup"] is not None
    orchestrator.process_user_message.assert_not_awaited()

    # 2) /termo boost 1h → ejecuta termo_modo directo y graba en historial
    context.args = ["boost", "1h"]
    update = _text_update("/termo boost 1h")
    await termo_command(update, context)
    mcp.call_tool.assert_any_await("termo_modo", {"modo": "boost", "minutos": 60})
    orchestrator.record_exchange.assert_awaited()
    assert "boost" in update.message.reply_text.await_args.args[0].lower()

    # 3) /termo off 24h → pide confirmación 1-toque sin llamar todavía a termo_modo(off)
    mcp.call_tool.reset_mock()
    context.args = ["off", "24h"]
    update = _text_update("/termo off 24h")
    await termo_command(update, context)
    mcp.call_tool.assert_not_awaited()
    off_reply = update.message.reply_text.await_args
    assert "Confirmación de apagado" in off_reply.args[0]
    confirm_btn = off_reply.kwargs["reply_markup"].inline_keyboard[0][0]
    assert confirm_btn.callback_data.startswith(TERMO_OFF_OK_PREFIX)

    # 4) Callback termo_ask:off_24h → pide confirmación, y termo_off_ok:... ejecuta OFF
    cb_update = MagicMock()
    cb_update.callback_query.answer = AsyncMock()
    cb_update.callback_query.edit_message_text = AsyncMock()
    cb_update.callback_query.from_user.id = 7
    cb_update.callback_query.data = f"{TERMO_ASK_PREFIX}off_24h"
    await callback_query_handler(cb_update, context)
    cb_kb = cb_update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    ok_data = cb_kb.inline_keyboard[0][0].callback_data
    assert ok_data.startswith(TERMO_OFF_OK_PREFIX)

    cb_update.callback_query.data = ok_data
    await callback_query_handler(cb_update, context)
    called_off = [c for c in mcp.call_tool.await_args_list if c.args[0] == "termo_modo"]
    assert len(called_off) == 1 and called_off[0].args[1]["modo"] == "off"
    assert called_off[0].args[1]["hasta"]

    # 5) Callback termo_cmd:auto → cambia a auto en vivo
    cb_update.callback_query.data = f"{TERMO_CMD_PREFIX}auto"
    await callback_query_handler(cb_update, context)
    mcp.call_tool.assert_any_await("termo_modo", {"modo": "auto"})


@pytest.mark.asyncio
async def test_memory_undo_button_delivered_and_restores_previous_content(tmp_path):
    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import (
        MEM_UNDO_PREFIX,
        _deliver_result,
        callback_query_handler,
    )
    from alfred.llm.types import ToolCall
    from alfred.memory.longterm import LongTermMemory
    from alfred.security.approval import MemoryUndoRegistry

    vault = tmp_path / "vault"
    vault.mkdir()
    ltm = LongTermMemory(vault, "02_Areas/Alfred")
    ltm.ensure_files()
    before = ltm.read("memory")
    ltm.add("memory", "Dato que quiero deshacer")
    assert "Dato que quiero deshacer" in ltm.read("memory")

    undo_reg = MemoryUndoRegistry()
    snap = undo_reg.register("7", {"memory": before})

    # _deliver_result adjunta el botón «↩️ Deshacer cambio en memoria»
    update = _text_update("anota esto")
    result = ProcessResult(
        text="Anotado.",
        executed_calls=[
            ToolCall(
                id="1",
                name="memory_add",
                arguments={"file": "memory", "text": "Dato que quiero deshacer"},
            )
        ],
        memory_undo_id=snap.id,
    )
    await _deliver_result(update, result)
    sent = update.message.reply_text.await_args
    btn = sent.kwargs["reply_markup"].inline_keyboard[0][0]
    assert "Deshacer" in btn.text
    assert btn.callback_data == f"{MEM_UNDO_PREFIX}{snap.id}"

    # Pulsar el botón restaura MEMORY.md y elimina el teclado
    orchestrator = MagicMock()
    orchestrator.long_term_memory = ltm
    orchestrator.memory_undo_registry = undo_reg
    orchestrator.action_registry = MagicMock()

    context = MagicMock()
    context.bot_data = {"orchestrator": orchestrator, "timezone": "Europe/Madrid"}

    cb_update = MagicMock()
    cb_update.callback_query.answer = AsyncMock()
    cb_update.callback_query.edit_message_text = AsyncMock()
    cb_update.callback_query.data = btn.callback_data
    cb_update.callback_query.message.text = "Anotado."
    cb_update.callback_query.message.text_html = "Anotado."

    await callback_query_handler(cb_update, context)
    assert ltm.read("memory") == before
    edit_call = cb_update.callback_query.edit_message_text.await_args
    assert "MEMORY.md restaurado" in edit_call.args[0]
    assert edit_call.kwargs["reply_markup"] is None

    # Segundo toque: avisa de que ya fue deshecho
    await callback_query_handler(cb_update, context)
    second_edit = cb_update.callback_query.edit_message_text.await_args
    assert "ya expiró o ya fue deshecho" in second_edit.args[0]


@pytest.mark.asyncio
async def test_reply_to_message_injects_quoted_context_and_redacts():
    from types import SimpleNamespace

    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import text_message_handler
    from alfred.security.redaction import redact_sensitive_data

    replied = SimpleNamespace(
        text="🌅 Morning Briefing\n• Renovar seguro (IBAN ES9121000418450200051332)",
        caption=None,
        photo=None,
        document=None,
        voice=None,
        audio=None,
        from_user=SimpleNamespace(is_bot=True),
        date=datetime(2026, 11, 23, 7, 0, tzinfo=timezone.utc),
    )
    update = _text_update("Pásalo a mañana por la tarde")
    update.message.reply_to_message = replied
    update.message.quote = SimpleNamespace(text="Renovar seguro")

    orchestrator = MagicMock()
    orchestrator.redact = redact_sensitive_data
    orchestrator.process_user_message = AsyncMock(return_value=ProcessResult(text="Hecho."))

    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    context.bot_data = {"orchestrator": orchestrator, "timezone": "Europe/Madrid"}

    await text_message_handler(update, context)

    sent_text = orchestrator.process_user_message.await_args.kwargs["text"]
    assert "[↩️ En respuesta al mensaje de Alfred (2026-11-23 08:00)]" in sent_text
    assert "Fragmento citado: «Renovar seguro»" in sent_text
    assert "🌅 Morning Briefing" in sent_text
    assert "ES9121000418450200051332" not in sent_text
    assert sent_text.endswith("Pásalo a mañana por la tarde")
    assert orchestrator.process_user_message.await_args.kwargs["attachments"] is None


@pytest.mark.asyncio
async def test_reply_to_photo_attaches_quoted_image_and_bare_url_reply_skips_read_later():
    from types import SimpleNamespace

    from alfred.agent.loop import ProcessResult
    from alfred.gateway.handlers import text_message_handler

    fake_file = MagicMock()
    fake_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"jpeg-bytes"))
    fake_photo = MagicMock()
    fake_photo.get_file = AsyncMock(return_value=fake_file)

    replied = SimpleNamespace(
        text=None,
        caption="Ticket de compra",
        photo=[fake_photo],
        document=None,
        voice=None,
        audio=None,
        from_user=SimpleNamespace(is_bot=False),
        date=datetime(2026, 11, 23, 10, 30, tzinfo=timezone.utc),
    )
    update = _text_update("https://ejemplo.com/factura")
    update.message.reply_to_message = replied
    update.message.quote = None

    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock(return_value=ProcessResult(text="Revisado."))
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    context.bot_data = {"orchestrator": orchestrator, "timezone": "Europe/Madrid"}

    await text_message_handler(update, context)

    kwargs = orchestrator.process_user_message.await_args.kwargs
    assert "[↩️ En respuesta al mensaje de Usuario (2026-11-23 11:30)]" in kwargs["text"]
    assert "[📷 Imagen adjunta en el mensaje citado]" in kwargs["text"]
    assert "Ticket de compra" in kwargs["text"]
    # Al responder a un mensaje con una URL, no debe secuestrarla como «Leer después»
    assert "Enlace compartido para leer después" not in kwargs["text"]
    assert kwargs["text"].endswith("https://ejemplo.com/factura")
    assert len(kwargs["attachments"]) == 1
    assert kwargs["attachments"][0].data == b"jpeg-bytes"


@pytest.mark.asyncio
async def test_think_command_includes_replied_message_even_without_args():
    from types import SimpleNamespace

    from alfred.gateway.handlers import think_command

    replied = SimpleNamespace(
        text="Propuesta de compra de vivienda con tipo fijo al 2,8 %.",
        caption=None,
        photo=None,
        document=None,
        voice=None,
        audio=None,
        from_user=SimpleNamespace(is_bot=False),
        date=datetime(2026, 11, 23, 11, 0, tzinfo=timezone.utc),
    )
    captured = []

    def capture_task(coro, update=None):
        captured.append(coro)
        coro.close()

    thinker = MagicMock(busy=False, model_label="gemini-4-argon-high")
    update = _text_update("/pensar")
    update.message.reply_to_message = replied
    update.message.quote = None
    context = MagicMock()
    context.args = []
    context.bot_data = {"deep_thinker": thinker, "timezone": "Europe/Madrid"}
    context.application.create_task = MagicMock(side_effect=capture_task)

    await think_command(update, context)

    # Se lanzó la tarea en segundo plano pese a no llevar argumentos extra
    context.application.create_task.assert_called_once()
    assert "Pensando a fondo" in update.message.reply_text.await_args.args[0]


# --- Comandos sin LLM (0 tokens): /patrimonio, /gastos, /vencimientos, /mercados, /salud ---


def _quick_update():
    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    return update


def _quick_context(**bot_data):
    context = MagicMock()
    orchestrator = MagicMock()
    context.bot_data = {"timezone": "Europe/Madrid", "orchestrator": orchestrator, **bot_data}
    return context, orchestrator


def test_quick_commands_are_registered():
    from alfred.gateway.bot import DEFAULT_COMMANDS

    names = {cmd.command for cmd in DEFAULT_COMMANDS}
    assert {"patrimonio", "gastos", "vencimientos", "mercados", "salud"} <= names


async def test_start_lists_the_quick_commands():
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    await start_command(update, MagicMock())
    text = update.message.reply_text.call_args.args[0]
    for command in ("/patrimonio", "/gastos", "/vencimientos", "/mercados", "/salud"):
        assert command in text


async def test_wealth_command_reuses_update_wealth_and_its_keyboard(monkeypatch):
    from alfred.gateway import quick
    from alfred.gateway.media import FIN_SYNC_CALLBACK, FIN_UPDATE_CALLBACK

    monkeypatch.setattr(quick, "update_wealth", AsyncMock(return_value="💶 <b>Patrimonio</b>"))
    update = _quick_update()
    context, orchestrator = _quick_context(mcp_manager=MagicMock())
    await quick.wealth_command(update, context)
    kwargs = update.effective_message.reply_text.call_args.kwargs
    data = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert data == [FIN_SYNC_CALLBACK, FIN_UPDATE_CALLBACK]
    assert orchestrator.mock_calls == []


async def test_spending_command_without_folio(monkeypatch):
    from alfred.gateway import quick

    monkeypatch.setattr(quick, "monthly_spending_section", AsyncMock(return_value=None))
    update = _quick_update()
    context, orchestrator = _quick_context(mcp_manager=MagicMock())
    await quick.spending_command(update, context)
    assert "No he podido consultar Folio" in update.effective_message.reply_text.call_args.args[0]
    assert orchestrator.mock_calls == []


def test_due_list_is_sorted_and_counts_unparsed_lines():
    from alfred.gateway.quick import format_due_list

    text = "- 2027-03-10 | Seguro <coche>\n- 2027-01-20 | ITV\n- mañana | algo\n"
    out = format_due_list(text, date(2027, 1, 10))
    assert out.index("ITV") < out.index("Seguro")
    assert "&lt;coche&gt;" in out and "en 10 días" in out
    assert "1 línea(s)" in out


async def test_due_dates_command_reads_the_vault_file():
    from alfred.gateway.quick import due_dates_command

    engine = MagicMock()
    engine.long_term_memory.read_due_dates = MagicMock(return_value="- 2099-01-01 | Renovar DNI\n")
    update = _quick_update()
    context, orchestrator = _quick_context(proactivity_engine=engine)
    await due_dates_command(update, context)
    assert "Renovar DNI" in update.effective_message.reply_text.call_args.args[0]
    assert orchestrator.mock_calls == []


def test_tradeando_block_formats_status_and_session():
    from alfred.gateway.quick import format_tradeando_block

    status = {
        "health": {"ok": True, "alert": False},
        "symbols": {"TSLA": {"position": {"qty": 1}}, "NVDA": {"position": None}},
    }
    out = format_tradeando_block(status, {"events": [{}, {}], "pnl_cash_net": -12.5})
    assert "Funciona con normalidad" in out
    assert "<b>TSLA</b>: posición abierta" in out and "<b>NVDA</b>: sin posición" in out
    assert "2 aviso(s)" in out and "−12,50 $" in out
    alert = format_tradeando_block({"health": {"alert": True, "problem": "Sin <datos>"}}, None)
    assert "Sin &lt;datos&gt;" in alert
    assert "No he podido" in format_tradeando_block(None, None)


async def test_markets_command_without_bots():
    from alfred.gateway.quick import markets_command

    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=False)
    engine = MagicMock()
    engine.settings.stocks200wma_db_path = ""
    update = _quick_update()
    context, orchestrator = _quick_context(mcp_manager=mcp, proactivity_engine=engine)
    await markets_command(update, context)
    assert "No hay ningún bot" in update.effective_message.reply_text.call_args.args[0]


async def test_markets_command_shows_tradeando_and_disclaimer():
    from alfred.gateway.quick import markets_command

    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=True)
    mcp.call_json = AsyncMock(
        side_effect=[{"health": {"ok": True}, "symbols": {}}, {"events": [], "pnl_cash_net": 0}]
    )
    engine = MagicMock()
    engine.settings.stocks200wma_db_path = ""
    update = _quick_update()
    context, orchestrator = _quick_context(mcp_manager=mcp, proactivity_engine=engine)
    await markets_command(update, context)
    text = update.effective_message.reply_text.call_args.args[0]
    assert "Tradeando" in text and "no es una recomendación" in text
    assert orchestrator.mock_calls == []


async def test_health_command_does_not_touch_the_history(tmp_path):
    from alfred.gateway.quick import health_command
    from alfred.memory.db import init_db

    db_path = tmp_path / "t.db"
    await init_db(db_path)
    update = _quick_update()
    context, orchestrator = _quick_context(db_path=db_path)
    await health_command(update, context)
    assert "Aún no hay datos" in update.effective_message.reply_text.call_args.args[0]
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert orchestrator.mock_calls == []


async def test_spending_command_with_data_and_markets_with_stocks_do_not_call_llm(
    tmp_path, monkeypatch
):
    from alfred.finance import stocks200wma
    from alfred.gateway import quick

    monkeypatch.setattr(
        quick, "monthly_spending_section", AsyncMock(return_value="💳 **Gastos**\n- Comida: 100 €")
    )
    update = _quick_update()
    context, orchestrator = _quick_context(mcp_manager=MagicMock())
    await quick.spending_command(update, context)
    assert "Gastos" in update.effective_message.reply_text.call_args.args[0]
    assert orchestrator.mock_calls == []

    monkeypatch.setattr(
        stocks200wma,
        "load_status",
        lambda _s: stocks200wma.StocksStatus(vix=18.5),
    )
    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=False)
    engine = MagicMock()
    engine.settings.stocks200wma_db_path = str(tmp_path / "estado.sqlite3")
    update2 = _quick_update()
    context2, orchestrator2 = _quick_context(mcp_manager=mcp, proactivity_engine=engine)
    await quick.markets_command(update2, context2)
    text = update2.effective_message.reply_text.call_args.args[0]
    assert "200 WMA" in text and "no es una recomendación" in text
    assert orchestrator2.mock_calls == []
