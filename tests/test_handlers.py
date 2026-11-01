"""Tests para los handlers de comandos básicos."""

import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from telegram.constants import ParseMode

from norberto.gateway.handlers import (
    check_port_open,
    format_uptime,
    ping_command,
    start_command,
    status_command,
)


def test_format_uptime():
    """Verifica la conversión de segundos a texto legible."""
    assert format_uptime(45) == "45s"
    assert format_uptime(125) == "2m 5s"
    assert format_uptime(3665) == "1h 1m 5s"
    assert format_uptime(90061) == "1d 1h 1m 1s"


def test_check_port_open_invalid():
    """Un puerto local cerrado debe retornar False rápidamente sin colgarse."""
    # Puerto inusual que no debería estar escuchando
    assert check_port_open("127.0.0.1", 59999, timeout=0.1) is False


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
