"""Handlers de comandos, mensajes y callbacks para el Gateway de Telegram."""

import asyncio
import gc
import json
import logging
import os
import signal
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from alfred.gateway.formatting import (
    markdown_to_telegram_html,
    split_long_message,
    strip_html_tags,
)
from alfred.memory.db import clear_history
from alfred.security.permissions import PermissionLevel
from alfred.system.obsidian import is_obsidian_running, start_obsidian

logger = logging.getLogger("alfred.gateway.handlers")
START_TIME = time.time()


def format_uptime(seconds: float) -> str:
    """Convierte segundos en formato legible de tiempo activo."""
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, sec = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if sec > 0 or not parts:
        parts.append(f"{sec}s")
    return " ".join(parts)


async def send_safe_reply(update: Update, text: str) -> None:
    """Envía un texto dividiéndolo en fragmentos si excede 4000 caracteres con formateo HTML nativo y fallback seguro."""
    msg = update.effective_message
    if not msg or not hasattr(msg, "reply_text"):
        return

    # B4: Dividir en Markdown respetando párrafos antes de convertir a HTML para evitar etiquetas partidas
    raw_chunks = split_long_message(text, max_length=3500)
    if not raw_chunks:
        return

    for raw_chunk in raw_chunks:
        chunk = markdown_to_telegram_html(raw_chunk)
        try:
            await msg.reply_text(chunk, parse_mode=ParseMode.HTML)
        except BadRequest as e:
            logger.warning("Error al enviar con ParseMode.HTML (%s). Fallback a texto limpio.", e)
            try:
                clean_text = strip_html_tags(chunk)
                await msg.reply_text(clean_text, parse_mode=None)
            except Exception as ex:
                logger.error("Error crítico enviando mensaje: %s", ex)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Alfred</b> a su servicio.\n\n"
        "Asistente personal proactivo y autónomo activo en su equipo local.\n\n"
        "<b>Comandos disponibles:</b>\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /status — Diagnóstico del daemon, recursos y modo de reposo\n"
        "• /tone — Consultar o cambiar el tono (jarvis, cercano, ejecutivo, mentor)\n"
        "• /sleep — Entrar en modo hibernación (standby de bajo consumo)\n"
        "• /wake — Despertar del modo hibernación\n"
        "• /clear — Reiniciar sesión y archivar contexto activo\n"
        "• /shutdown — Apagar completamente el proceso en el PC\n\n"
        "<i>Puede escribirme en lenguaje natural o enviarme notas de voz.</i>"
    )
    await update.message.reply_text(welcome_text, parse_mode=ParseMode.HTML)


async def ping_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /ping: Verificación rápida de latencia."""
    if not update.message:
        return

    msg_date = update.message.date
    now = datetime.now(timezone.utc)
    latency_ms = int((now - msg_date).total_seconds() * 1000)
    latency_str = f"{latency_ms} ms" if latency_ms >= 0 else "0 ms"

    await update.message.reply_text(
        f"🏓 <b>Pong</b>\nConectividad activa (Latencia estimada: <code>{latency_str}</code>).",
        parse_mode=ParseMode.HTML,
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /status: Diagnóstico de recursos, uptime, MCP y Obsidian."""
    if not update.message:
        return

    uptime = format_uptime(time.time() - START_TIME)
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    alfred_ram_mb = mem_info.rss / (1024 * 1024)
    cpu_percent = process.cpu_percent(interval=None)

    sys_mem = psutil.virtual_memory()
    sys_ram_used_gb = sys_mem.used / (1024 * 1024 * 1024)
    sys_ram_total_gb = sys_mem.total / (1024 * 1024 * 1024)
    sys_ram_pct = sys_mem.percent

    # Obsidian status
    obsidian_online = is_obsidian_running()
    obsidian_status = (
        "🟢 En ejecución (REST API lista)"
        if obsidian_online
        else "🟡 Cerrado / Inactivo (vault directo OK)"
    )

    # MCP tools count
    mcp_mgr = context.bot_data.get("mcp_manager")
    tool_count = len(mcp_mgr.get_tools()) if mcp_mgr else 0

    llm_info = context.bot_data.get("llm_model", "gemini-2.5-flash")
    is_sleeping = context.bot_data.get("is_sleeping", False)
    mode_str = "🌙 Hibernando (Standby)" if is_sleeping else "☀️ Activo y a la escucha"

    engine = context.bot_data.get("proactivity_engine")
    next_briefing_str = "No programado"
    if engine and hasattr(engine, "get_next_run"):
        next_run = engine.get_next_run("morning_briefing")
        if next_run:
            next_briefing_str = next_run.strftime("%d/%m/%Y %H:%M")

    status_text = (
        "📊 <b>Estado del Sistema — Alfred</b>\n\n"
        f"• <b>Modo operativo:</b> <code>{mode_str}</code>\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Modelo LLM:</b> <code>{llm_info}</code>\n"
        f"• <b>Herramientas MCP activas:</b> <code>{tool_count}</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{alfred_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro)\n"
        f"• <b>Fase actual:</b> <code>Fase 4 (Motor Proactivo Activo)</code>\n"
        f"• <b>Próximo Morning Briefing:</b> <code>{next_briefing_str}</code>"
    )

    reply_markup = None
    if not obsidian_online:
        # Añadir botón interactivo para levantar Obsidian
        keyboard = [
            [
                InlineKeyboardButton(
                    "🚀 Iniciar Obsidian en el escritorio", callback_data="start_obsidian"
                )
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        status_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
    )


async def briefing_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /briefing: Genera el Morning Briefing bajo demanda de forma inmediata."""
    msg = update.effective_message
    if not msg:
        return

    orchestrator = context.bot_data.get("orchestrator")
    if not orchestrator:
        await msg.reply_text("❌ El orquestador LLM no está activo actualmente.")
        return

    status_msg = await msg.reply_text(
        "⏳ <i>Consultando agenda, calendario y notas para su Morning Briefing...</i>",
        parse_mode=ParseMode.HTML,
    )

    tone = context.bot_data.get("alfred_tone", "jarvis")
    prompt = (
        "Genera el Morning Briefing oficial de hoy. "
        "Consulta los eventos y compromisos de hoy en Google Calendar (gcal_list_events), "
        "y verifica si hay notas o tareas prioritarias para hoy en Obsidian. "
        "Presenta un resumen ejecutivo estructurado con viñetas y emojis, destacando prioridades, horarios y enfoque."
    )

    try:
        result = await orchestrator.process_user_message(
            text=prompt,
            session_id="manual_briefing",
            tone=tone,
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
        await send_safe_reply(update, result.text)
    except Exception as exc:
        logger.error("Error al generar briefing bajo demanda: %s", exc)
        await status_msg.edit_text(
            f"❌ Error al generar el briefing: {exc}",
            parse_mode=None,
        )


async def sleep_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /sleep: Pone a Alfred en modo hibernación / reposo profundo."""
    if not update.message:
        return

    if context.bot_data.get("is_sleeping", False):
        await update.message.reply_text(
            "🌙 <i>Alfred ya se encuentra en modo hibernación.</i>\n\n"
            "Puede despertarme en cualquier momento enviándome cualquier mensaje o con /wake.",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["is_sleeping"] = True
    transcriber = context.bot_data.get("transcriber")
    if transcriber and hasattr(transcriber, "unload_model"):
        transcriber.unload_model()

    gc.collect()

    sleep_text = (
        "🌙 <b>Modo Hibernación activado</b>\n\n"
        "Alfred ha entrado en reposo profundo:\n"
        "• Consumo al mínimo absoluto (~0.0% CPU en reposo, RAM reducida).\n"
        "• Modelos de voz Whisper descargados de memoria.\n"
        "• En espera ligera de mensajes (wake-on-message activo).\n\n"
        "<i>Para reactivarme, simplemente envíeme cualquier mensaje de texto o nota de voz, o use /wake.</i>"
    )
    await update.message.reply_text(sleep_text, parse_mode=ParseMode.HTML)


async def wake_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /wake: Despierta a Alfred del modo hibernación."""
    if not update.message:
        return

    if not context.bot_data.get("is_sleeping", False):
        await update.message.reply_text(
            "☀️ <i>Alfred ya se encuentra plenamente despierto y activo a su servicio.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["is_sleeping"] = False
    wake_text = (
        "☀️ <b>¡A sus órdenes!</b>\n\n"
        "Alfred se ha reactivado y vuelve a estar a su entera disposición."
    )
    await update.message.reply_text(wake_text, parse_mode=ParseMode.HTML)


async def shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /shutdown: Solicita confirmación para detener por completo el proceso de Alfred en el PC."""
    if not update.message:
        return

    confirm_text = (
        "🛑 <b>Confirmación de Apagado Total</b>\n\n"
        "¿Desea cerrar y detener completamente el proceso de Alfred en este ordenador?\n\n"
        "⚠️ <i>Nota: Una vez apagado, Alfred dejará de responder en Telegram hasta que vuelva a iniciarlo manualmente desde la terminal de su PC o mediante systemd.</i>"
    )
    keyboard = [
        [
            InlineKeyboardButton("🛑 Sí, apagar Alfred", callback_data="sys_shutdown:confirm"),
            InlineKeyboardButton("❌ Cancelar", callback_data="sys_shutdown:cancel"),
        ]
    ]
    await update.message.reply_text(
        confirm_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /clear: Archiva el contexto de la sesión actual en memoria."""
    if not update.message or not update.effective_user:
        return

    db_path: Path = context.bot_data.get("db_path", Path("alfred.db"))
    session_id = str(update.effective_user.id)

    archived_count = await clear_history(db_path, session_id=session_id)
    await update.message.reply_text(
        f"🧹 <b>Contexto reiniciado con éxito.</b>\n"
        f"Se han archivado <code>{archived_count}</code> mensajes anteriores. Comenzamos una sesión limpia.",
        parse_mode=ParseMode.HTML,
    )


async def tone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /tone: Consulta o cambia el tono conversacional de Alfred."""
    if not update.message:
        return

    from alfred.agent.prompt import TONOS_DISPONIBLES

    current_tone = context.bot_data.get("alfred_tone", "jarvis")
    args = context.args or []

    if not args:
        tonos_list = "\n".join(
            f"• <b>{nombre}</b>: {desc.split('.')[0]}."
            for nombre, desc in TONOS_DISPONIBLES.items()
        )
        msg_text = (
            f"🎭 <b>Tono actual:</b> <code>{current_tone}</code>\n\n"
            "<b>Tonos disponibles:</b>\n"
            f"{tonos_list}\n\n"
            "<i>Para cambiarlo, usa:</i> <code>/tone &lt;nombre&gt;</code>\n"
            "<i>Ejemplo:</i> <code>/tone cercano</code> o <code>/tone ejecutivo</code>"
        )
        await update.message.reply_text(msg_text, parse_mode=ParseMode.HTML)
        return

    nuevo_tono = args[0].lower()
    if nuevo_tono not in TONOS_DISPONIBLES:
        opciones = ", ".join(f"<code>{t}</code>" for t in TONOS_DISPONIBLES)
        await update.message.reply_text(
            f"⚠️ Tono no reconocido: <code>{nuevo_tono}</code>.\nOpciones válidas: {opciones}",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["alfred_tone"] = nuevo_tono
    await update.message.reply_text(
        f"🎭 <b>Tono actualizado:</b> <code>{nuevo_tono}</code>\n"
        f"<i>{TONOS_DISPONIBLES[nuevo_tono]}</i>",
        parse_mode=ParseMode.HTML,
    )


async def dispatch_approval_request(update: Update, action) -> None:
    """Genera el mensaje interactivo con inline keyboard para solicitar confirmación."""
    msg = update.effective_message
    if not msg or not hasattr(msg, "reply_text"):
        return

    call = action.tool_call
    args_str = json.dumps(call.arguments, indent=2, ensure_ascii=False)
    if len(args_str) > 1200:
        args_str = args_str[:1200] + "\n  ... (truncado)"

    if action.permission == PermissionLevel.CONFIRM_DESTRUCTIVE:
        prompt_text = (
            "🚨 <b>ATENCIÓN: SOLICITUD DE ACCIÓN DESTRUCTIVA</b>\n\n"
            f"• <b>Herramienta:</b> <code>{call.name}</code>\n"
            f"• <b>Parámetros:</b>\n<pre>{args_str}</pre>\n\n"
            "⚠️ <i>Esta acción eliminará datos de forma permanente e irreversible.</i>\n"
            "¿Desea proceder con la eliminación?"
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "🗑️ Proceder al borrado", callback_data=f"destr_step1:{action.id}"
                ),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"reject:{action.id}"),
            ]
        ]
    else:
        prompt_text = (
            "📝 <b>Propuesta de acción supervisada:</b>\n\n"
            f"• <b>Herramienta:</b> <code>{call.name}</code>\n"
            f"• <b>Parámetros:</b>\n<pre>{args_str}</pre>\n\n"
            "¿Autoriza la ejecución de esta operación?"
        )
        keyboard = [
            [
                InlineKeyboardButton("✅ Aprobar", callback_data=f"approve:{action.id}"),
                InlineKeyboardButton("❌ Rechazar", callback_data=f"reject:{action.id}"),
            ]
        ]

    await msg.reply_text(
        prompt_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def text_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para mensajes de texto libre enviados por el usuario."""
    if (
        not update.message
        or not update.message.text
        or not update.effective_chat
        or not update.effective_user
    ):
        return

    orchestrator = context.bot_data.get("orchestrator")
    if not orchestrator:
        await update.message.reply_text(
            "⚠️ El orquestador de IA no está inicializado. Verifica la configuración de tu LLM."
        )
        return

    chat_id = update.effective_chat.id
    if context.bot_data.get("is_sleeping", False):
        context.bot_data["is_sleeping"] = False
        logger.info("Wake-on-message: Alfred se despierta ante mensaje de texto del usuario.")

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    session_id = str(update.effective_user.id)
    tone = context.bot_data.get("alfred_tone")
    try:
        result = await orchestrator.process_user_message(
            text=update.message.text,
            session_id=session_id,
            tone=tone,
        )

        if result.requires_approval:
            if result.text:
                await send_safe_reply(update, result.text)
            await dispatch_approval_request(update, result.pending_action)
        else:
            await send_safe_reply(update, result.text or "Entendido.")

    except Exception as e:
        logger.error("Error al procesar mensaje con el orquestador: %s", e, exc_info=True)
        await update.message.reply_text(f"⚠️ Ocurrió un error al procesar su solicitud: {e}")


async def voice_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para notas de voz o archivos de audio enviados por el usuario."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    transcriber = context.bot_data.get("transcriber")
    orchestrator = context.bot_data.get("orchestrator")

    if not transcriber:
        await update.message.reply_text("⚠️ El transcriptor de voz local no está habilitado.")
        return

    chat_id = update.effective_chat.id
    if context.bot_data.get("is_sleeping", False):
        context.bot_data["is_sleeping"] = False
        logger.info("Wake-on-voice: Alfred se despierta ante nota de voz del usuario.")

    await context.bot.send_chat_action(
        chat_id=chat_id,
        action=ChatAction.RECORD_VOICE,
    )

    with tempfile.NamedTemporaryFile(suffix=".oga", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        telegram_file = await voice.get_file()
        await telegram_file.download_to_drive(custom_path=tmp_path)

        transcription = await transcriber.transcribe(tmp_path, language="es")
        if not transcription:
            await update.message.reply_text(
                "🎙️ No pude captar texto con suficiente claridad en el audio. ¿Podría repetirlo?"
            )
            return

        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

        if orchestrator:
            session_id = str(update.effective_user.id)
            tone = context.bot_data.get("alfred_tone")
            user_text_with_tag = f"🎤 [Nota de voz transcrita]: {transcription}"
            result = await orchestrator.process_user_message(
                text=user_text_with_tag,
                session_id=session_id,
                tone=tone,
            )

            if result.requires_approval:
                if result.text:
                    await send_safe_reply(update, result.text)
                await dispatch_approval_request(update, result.pending_action)
            else:
                await send_safe_reply(update, result.text or "Entendido.")
        else:
            await update.message.reply_text(
                f'🗣️ Transcripción:\n<i>"{transcription}"</i>',
                parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        logger.error("Error al procesar nota de voz: %s", e, exc_info=True)
        await update.message.reply_text(f"⚠️ Error al procesar la nota de voz: {e}")
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


async def callback_query_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para gestionar interacciones con botones inline (Permission Gate y acciones)."""
    query = update.callback_query
    if not query:
        return

    await query.answer()
    data = query.data or ""
    orchestrator = context.bot_data.get("orchestrator")
    registry = orchestrator.action_registry if orchestrator else None

    # 1. Acción de control de Obsidian
    if data == "start_obsidian":
        await query.edit_message_text(
            "⏳ <b>Iniciando Obsidian en la sesión gráfica...</b>",
            parse_mode=ParseMode.HTML,
        )
        started = await start_obsidian()
        if started:
            await query.edit_message_text(
                "🟢 <b>Obsidian iniciado correctamente.</b>\nLa API REST y herramientas avanzadas están operativas.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await query.edit_message_text(
                "❌ <b>No se pudo iniciar Obsidian automáticamente.</b>\nPuede abrirlo manualmente en su escritorio.",
                parse_mode=ParseMode.HTML,
            )
        return

    # 2. Acciones de Apagado de Sistema
    if data == "sys_shutdown:cancel":
        await query.edit_message_text(
            "✅ <b>Apagado cancelado</b>\nAlfred continúa en servicio activo.",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "sys_shutdown:confirm":
        await query.edit_message_text(
            "🔌 <b>Apagando Alfred...</b>\n\n"
            "• Desconectando herramientas MCP.\n"
            "• Cerrando base de datos y memoria.\n"
            "• Proceso de sistema finalizado.\n\n"
            "<i>¡Hasta la próxima! Para reiniciarme en su PC ejecute <code>uv run alfred</code> o use el servicio systemd.</i>",
            parse_mode=ParseMode.HTML,
        )

        async def _graceful_exit():
            await asyncio.sleep(1.0)
            logger.info("Apagado ordenado solicitado por el usuario desde Telegram.")
            context.application.stop_running()
            os.kill(os.getpid(), signal.SIGINT)

        asyncio.create_task(_graceful_exit())
        return

    # 3. Acciones del Permission Gate
    if ":" not in data or not registry or not orchestrator:
        return

    action_type, action_id = data.split(":", 1)
    action = registry.get(action_id)

    if not action:
        await query.edit_message_text(
            "⚠️ <i>Esta acción ha expirado o ya fue procesada anteriormente.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    if action_type == "reject":
        registry.pop(action_id)
        await orchestrator.reject_action(action)
        await query.edit_message_text(
            f"❌ <b>Operación cancelada</b>\n<code>{action.tool_call.name}</code> no se ha ejecutado.",
            parse_mode=ParseMode.HTML,
        )

    elif action_type == "approve":
        registry.pop(action_id)
        await query.edit_message_text(
            f"⏳ <b>Ejecutando '{action.tool_call.name}'...</b>",
            parse_mode=ParseMode.HTML,
        )
        final_response = await orchestrator.execute_approved_action(action)
        await send_safe_reply(update, final_response)
        new_pending = registry.get_by_session(action.session_id)
        if new_pending:
            await dispatch_approval_request(update, new_pending)

    elif action_type == "destr_step1":
        # Segundo paso de confirmación destructiva
        call = action.tool_call
        confirm_text = (
            f"⚠️ <b>CONFIRMACIÓN DEFINITIVA</b>\n\n"
            f"¿Está absolutamente seguro de ejecutar el borrado permanente con <code>{call.name}</code>?\n"
            "<i>No será posible recuperar los datos destruidos.</i>"
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "⚠️ Confirmar borrado definitivo", callback_data=f"destr_step2:{action.id}"
                ),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"reject:{action.id}"),
            ]
        ]
        await query.edit_message_text(
            confirm_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif action_type == "destr_step2":
        registry.pop(action_id)
        await query.edit_message_text(
            f"🗑️ <b>Ejecutando borrado permanente con '{action.tool_call.name}'...</b>",
            parse_mode=ParseMode.HTML,
        )
        final_response = await orchestrator.execute_approved_action(action)
        await send_safe_reply(update, final_response)
