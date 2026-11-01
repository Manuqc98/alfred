"""Ensamblador y orquestador de la aplicación de Telegram (Long Polling)."""

import logging
from typing import Optional

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from norberto.agent.loop import AgentOrchestrator
from norberto.config import Settings
from norberto.gateway.auth import auth_guard
from norberto.gateway.handlers import (
    clear_command,
    ping_command,
    start_command,
    status_command,
    text_message_handler,
    voice_message_handler,
)
from norberto.voice.transcriber import WhisperTranscriber

logger = logging.getLogger("norberto.gateway.bot")


def create_bot_application(
    settings: Settings,
    orchestrator: Optional[AgentOrchestrator] = None,
    transcriber: Optional[WhisperTranscriber] = None,
) -> Application:
    """Construye y configura la instancia de Application de python-telegram-bot."""
    token = settings.telegram_bot_token.get_secret_value()
    application = Application.builder().token(token).build()

    # Inyección de metadatos y servicios en bot_data
    application.bot_data["allowed_user_id"] = settings.telegram_allowed_user_id
    application.bot_data["obsidian_host"] = settings.obsidian_host
    application.bot_data["obsidian_port"] = settings.obsidian_port
    application.bot_data["db_path"] = settings.database_path
    application.bot_data["llm_model"] = f"{settings.llm_provider}:{settings.llm_model}"
    application.bot_data["orchestrator"] = orchestrator
    application.bot_data["transcriber"] = transcriber

    # 1. Zero-Trust Auth Guard (group=-100)
    application.add_handler(TypeHandler(Update, auth_guard), group=-100)

    # 2. Comandos autorizados
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("ping", ping_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("clear", clear_command))

    # 3. Mensajes de Voz y Audio
    application.add_handler(
        MessageHandler(filters.VOICE | filters.AUDIO, voice_message_handler)
    )

    # 4. Mensajes de Texto Libre
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler)
    )

    logger.info(
        "Aplicación de Telegram configurada con éxito. Usuario autorizado ID: %s",
        settings.telegram_allowed_user_id,
    )

    return application
