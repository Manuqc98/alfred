"""Tests para los handlers de comandos básicos."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.constants import ParseMode

from norberto.gateway.handlers import (
    format_uptime,
    ping_command,
    start_command,
    status_command,
)
from norberto.system.obsidian import is_obsidian_running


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
    assert "Norberto" in args[0]
    assert "/tone" in args[0]
    assert "/briefing" not in args[0]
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
    assert kwargs.get("parse_mode") == ParseMode.HTML


@pytest.mark.asyncio
async def test_sleep_and_wake_commands():
    """Verifica la activación y desactivación del modo hibernación."""
    from norberto.gateway.handlers import sleep_command, wake_command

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
    from norberto.gateway.handlers import tone_command

    update = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {"norberto_tone": "jarvis"}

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
    assert context.bot_data["norberto_tone"] == "cercano"
    args, _ = update.message.reply_text.call_args
    assert "Tono actualizado:" in args[0]
    assert "cercano" in args[0]

    # 3. Intento con tono inválido
    update.message.reply_text.reset_mock()
    context.args = ["inventado"]
    await tone_command(update, context)
    assert context.bot_data["norberto_tone"] == "cercano"  # No cambia
    args, _ = update.message.reply_text.call_args
    assert "Tono no reconocido" in args[0]


@pytest.mark.asyncio
async def test_shutdown_command_and_cancel():
    """Verifica que /shutdown pida confirmación y que el botón cancelar funcione."""
    from norberto.gateway.handlers import callback_query_handler, shutdown_command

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
async def test_voice_message_handler_no_transcription_reply():
    """Verifica que al recibir una nota de voz se responda directamente sin enviar la transcripción previa."""
    from norberto.agent.loop import ProcessResult
    from norberto.gateway.handlers import voice_message_handler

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

    orchestrator.process_user_message.assert_called_once_with(
        text="🎤 [Nota de voz transcrita]: Texto de prueba transcrito",
        session_id="12345",
        tone=None,
    )
    # Debe enviar la respuesta y NUNCA el mensaje previo con la transcripción
    sent_texts = [call.args[0] for call in update.message.reply_text.call_args_list]
    assert any("Respuesta directa del bot" in t for t in sent_texts)
    assert not any('🗣️ <i>"Texto de prueba transcrito"</i>' in t for t in sent_texts)


def test_default_commands_include_tone():
    """Verifica que el catálogo de comandos sincronizados en Telegram incluye /tone."""
    from norberto.gateway.bot import DEFAULT_COMMANDS

    command_names = [cmd.command for cmd in DEFAULT_COMMANDS]
    assert "tone" in command_names
    assert "start" in command_names
    assert "status" in command_names
    assert "shutdown" in command_names
