"""Ensamblador y orquestador de la aplicación de Telegram (Long Polling)."""

import logging
from telegram import Update
from telegram.ext import Application, CommandHandler, TypeHandler

from norberto.config import Settings
from norberto.gateway.auth import auth_guard
from norberto.gateway.handlers import ping_command, start_command, status_command

logger = logging.getLogger("norberto.gateway.bot")


def create_bot_application(settings: Settings) -> Application:
    """Construye y configura la instancia de Application de python-telegram-bot.

    Configura:
    1. Datos compartidos en bot_data (ID autorizado, endpoints de servicios).
    2. Handler global de autenticación en group=-100 (prioridad absoluta).
    3. Handlers de comandos autorizados.
    """
    token = settings.telegram_bot_token.get_secret_value()
    application = Application.builder().token(token).build()

    # Inyección de metadatos de configuración en bot_data
    application.bot_data["allowed_user_id"] = settings.telegram_allowed_user_id
    application.bot_data["obsidian_host"] = settings.obsidian_host
    application.bot_data["obsidian_port"] = settings.obsidian_port

    # 1. Zero-Trust Auth Guard (group=-100)
    # Cualquier update (mensaje, callback, inline) pasa primero por aquí
    application.add_handler(TypeHandler(Update, auth_guard), group=-100)

    # 2. Comandos autorizados (group=0 por defecto)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("ping", ping_command))
    application.add_handler(CommandHandler("status", status_command))

    logger.info(
        "Aplicación de Telegram configurada con éxito. Usuario autorizado ID: %s",
        settings.telegram_allowed_user_id,
    )

    return application
