"""Ensamblador y orquestador de la aplicación de Telegram (Long Polling)."""

import logging
from pathlib import Path, PurePosixPath
from typing import Optional

from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from alfred.agent.deep_think import DeepThinker
from alfred.agent.loop import AgentOrchestrator
from alfred.agent.prompt import TONOS_DISPONIBLES
from alfred.config import Settings
from alfred.gateway.auth import auth_guard
from alfred.gateway.handlers import (
    briefing_command,
    callback_query_handler,
    clear_command,
    document_message_handler,
    due_dates_command,
    error_handler,
    health_command,
    leer_command,
    markets_command,
    nota_command,
    photo_message_handler,
    ping_command,
    reminders_command,
    routines_command,
    shutdown_command,
    sleep_command,
    spending_command,
    start_command,
    status_command,
    termo_command,
    text_message_handler,
    think_command,
    tone_command,
    usage_command,
    voice_message_handler,
    wake_command,
    wealth_command,
)
from alfred.gym.planner import GymPlanner
from alfred.health.receiver import HealthReceiver
from alfred.mcp.client import MCPManager
from alfred.memory.db import close_db_connections, enable_db_pool, get_state, init_db
from alfred.memory.longterm import LongTermMemory
from alfred.proactivity.engine import ProactivityEngine
from alfred.vault.capture import ExtractStore, VaultWriter
from alfred.vault.documents import SUMMARY_TAG, DocumentLibrary, DocumentRoute
from alfred.vault.drive_outbox import DriveOutbox
from alfred.vault.index import HybridVaultIndex
from alfred.voice.transcriber import GeminiTranscriber, WhisperTranscriber

logger = logging.getLogger("alfred.gateway.bot")

DEFAULT_COMMANDS = [
    BotCommand("start", "Saludo inicial y bienvenida"),
    BotCommand("ping", "Comprobar latencia y conectividad"),
    BotCommand("status", "Diagnóstico del daemon, memoria y Obsidian"),
    BotCommand("briefing", "Generar el Morning Briefing bajo demanda"),
    BotCommand("pensar", "Pensarlo a fondo con Gemini 4 Argon"),
    BotCommand("rutinas", "Planificar la semana de gimnasio"),
    BotCommand("termo", "Estado y control directo del termo"),
    BotCommand("consumo", "Gasto estimado de Gemini este mes"),
    BotCommand("patrimonio", "Patrimonio neto y KPIs de Folio (sin IA)"),
    BotCommand("gastos", "Gastos del mes en Folio (sin IA)"),
    BotCommand("vencimientos", "Vencimientos de VENCIMIENTOS.md (sin IA)"),
    BotCommand("mercados", "Tradeando y medias de 200 semanas (sin IA)"),
    BotCommand("salud", "Resumen del reloj: anoche y la semana (sin IA)"),
    BotCommand("reminders", "Ver y cancelar recordatorios y tareas programadas"),
    BotCommand("nota", "Captura rápida en el vault"),
    BotCommand("leer", "Enlaces pendientes de leer"),
    BotCommand("tone", "Consultar o cambiar el tono de Alfred"),
    BotCommand("sleep", "Entrar en modo hibernación"),
    BotCommand("wake", "Despertar del modo hibernación"),
    BotCommand("clear", "Reiniciar sesión y archivar contexto activo"),
    BotCommand("shutdown", "Apagar completamente el daemon en el PC"),
]


def create_bot_application(
    settings: Settings,
    orchestrator: Optional[AgentOrchestrator] = None,
    transcriber: Optional[WhisperTranscriber | GeminiTranscriber] = None,
    mcp_manager: Optional[MCPManager] = None,
    long_term_memory: Optional[LongTermMemory] = None,
    vault_writer: Optional[VaultWriter] = None,
    vault_index: Optional[HybridVaultIndex] = None,
    deep_thinker: Optional[DeepThinker] = None,
    gym_planner: Optional[GymPlanner] = None,
) -> Application:
    """Construye y configura la instancia de Application de python-telegram-bot."""
    token = settings.telegram_bot_token.get_secret_value()

    async def on_post_init(app: Application) -> None:
        """Inicialización asíncrona dentro del bucle de eventos activo."""
        logger.info("Ejecutando post_init: inicializando base de datos SQLite...")
        enable_db_pool()
        await init_db(settings.database_path)

        saved_tone = await get_state(settings.database_path, "tone")
        if saved_tone in TONOS_DISPONIBLES:
            app.bot_data["alfred_tone"] = saved_tone

        if long_term_memory:
            long_term_memory.ensure_files()

        if vault_index:
            try:
                await vault_index.sync_lexical(force=True)
            except Exception as exc:
                logger.warning(
                    "No se pudo sincronizar el índice léxico del vault (%s).", type(exc).__name__
                )
            vault_index.schedule_embedding_refresh()

        if mcp_manager:
            logger.info("Iniciando conexiones con servidores MCP...")
            await mcp_manager.start()
            logger.info("MCP Manager activo con %d herramientas.", len(mcp_manager.get_tools()))
            if orchestrator:
                visible, hidden, chars = orchestrator.catalog_stats()
                logger.info(
                    "Catálogo LLM: %d visibles, %d ocultas, %d caracteres", visible, hidden, chars
                )

        try:
            await app.bot.set_my_commands(DEFAULT_COMMANDS)
            logger.info(
                "Comandos de Telegram sincronizados exitosamente (%d comandos).",
                len(DEFAULT_COMMANDS),
            )
        except Exception as exc:
            logger.warning("No se pudieron registrar los comandos en Telegram: %s", exc)

        if "proactivity_engine" in app.bot_data:
            logger.info("Iniciando Motor Proactivo...")
            await app.bot_data["proactivity_engine"].start()

        receiver = app.bot_data.get("health_receiver")
        if receiver:
            try:
                await receiver.start()
            except Exception as exc:
                # Sin receptor Alfred sigue funcionando: solo faltarán los datos del reloj
                logger.error("No se pudo arrancar el receptor de salud: %s", exc)
                app.bot_data["health_receiver"] = None

    async def on_post_shutdown(app: Application) -> None:
        """Cierre ordenado de subprocesos, motor proactivo y sesiones MCP."""
        if vault_index:
            await vault_index.close()

        if "proactivity_engine" in app.bot_data:
            app.bot_data["proactivity_engine"].stop()

        if app.bot_data.get("health_receiver"):
            await app.bot_data["health_receiver"].stop()

        if mcp_manager:
            logger.info("Cerrando sesiones y subprocesos MCP...")
            await mcp_manager.close()

        if transcriber:
            transcriber.unload_model()

        await close_db_connections()

    application = (
        Application.builder()
        .token(token)
        .post_init(on_post_init)
        .post_shutdown(on_post_shutdown)
        .build()
    )

    # Inyección de metadatos y servicios en bot_data
    application.bot_data["allowed_user_id"] = settings.telegram_allowed_user_id
    application.bot_data["obsidian_host"] = settings.obsidian_host
    application.bot_data["obsidian_port"] = settings.obsidian_port
    application.bot_data["db_path"] = settings.database_path
    application.bot_data["llm_model"] = f"{settings.llm_provider}:{settings.llm_model}"
    application.bot_data["alfred_tone"] = settings.alfred_tone
    application.bot_data["read_later_note"] = settings.read_later_note
    application.bot_data["timezone"] = settings.timezone
    application.bot_data["vault_index"] = vault_index
    application.bot_data["health_receiver"] = HealthReceiver.from_settings(settings)
    application.bot_data["orchestrator"] = orchestrator
    application.bot_data["transcriber"] = transcriber
    application.bot_data["mcp_manager"] = mcp_manager
    application.bot_data["vault_writer"] = vault_writer
    application.bot_data["extract_store"] = ExtractStore(
        settings.vault_path, settings.finance_extracts_dir, timezone=settings.timezone
    )
    drive_outbox = DriveOutbox(Path(settings.drive_outbox_dir).expanduser())
    drive_outbox.purge()
    application.bot_data["drive_outbox"] = drive_outbox
    application.bot_data["document_library"] = DocumentLibrary(
        settings.vault_path,
        DocumentRoute(
            SUMMARY_TAG,
            notes_dir=PurePosixPath(settings.capture_note_template).parent.as_posix(),
            attachments_dir=settings.document_attachments_dir,
        ),
        protected_dirs=[settings.alfred_vault_dir],
        timezone=settings.timezone,
    )
    application.bot_data["deep_thinker"] = deep_thinker
    application.bot_data["gym_planner"] = gym_planner
    application.bot_data["proactivity_engine"] = ProactivityEngine(
        application, settings, long_term_memory=long_term_memory
    )

    async def notify_owner(text: str) -> None:
        await application.bot.send_message(
            chat_id=settings.telegram_allowed_user_id, text=text, parse_mode=ParseMode.HTML
        )

    if orchestrator and orchestrator.budget:
        orchestrator.budget.notifier = notify_owner

    # 1. Zero-Trust Auth Guard (group=-100)
    application.add_handler(TypeHandler(Update, auth_guard), group=-100)

    # 2. Comandos autorizados
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("ping", ping_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("briefing", briefing_command))
    application.add_handler(CommandHandler("pensar", think_command))
    application.add_handler(CommandHandler("rutinas", routines_command))
    application.add_handler(CommandHandler("termo", termo_command))
    application.add_handler(CommandHandler("consumo", usage_command))
    application.add_handler(CommandHandler("patrimonio", wealth_command))
    application.add_handler(CommandHandler("gastos", spending_command))
    application.add_handler(CommandHandler("vencimientos", due_dates_command))
    application.add_handler(CommandHandler("mercados", markets_command))
    application.add_handler(CommandHandler("salud", health_command))
    application.add_handler(CommandHandler("reminders", reminders_command))
    application.add_handler(CommandHandler("nota", nota_command))
    application.add_handler(CommandHandler("leer", leer_command))
    application.add_handler(CommandHandler("tone", tone_command))
    application.add_handler(CommandHandler("sleep", sleep_command))
    application.add_handler(CommandHandler("wake", wake_command))
    application.add_handler(CommandHandler("clear", clear_command))
    application.add_handler(CommandHandler("shutdown", shutdown_command))

    # 3. Callbacks interactivos (Permission Gate y control de Obsidian)
    application.add_handler(CallbackQueryHandler(callback_query_handler))

    # 4. Mensajes de Voz y Audio, fotos y documentos
    application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_message_handler))
    application.add_handler(MessageHandler(filters.PHOTO, photo_message_handler))
    application.add_handler(MessageHandler(filters.Document.ALL, document_message_handler))

    # 5. Mensajes de Texto Libre
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))

    # 6. Errores no capturados (cortes de red del long polling incluidos)
    application.add_error_handler(error_handler)

    logger.info(
        "Aplicación de Telegram configurada con éxito. Usuario autorizado ID: %s",
        settings.telegram_allowed_user_id,
    )

    return application
