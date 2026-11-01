"""Handlers de comandos, mensajes y callbacks para el Gateway de Telegram."""

import json
import logging
import os
import socket
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psutil
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from norberto.gateway.formatting import split_long_message
from norberto.memory.db import clear_history
from norberto.security.permissions import PermissionLevel
from norberto.system.obsidian import is_obsidian_running, start_obsidian

logger = logging.getLogger("norberto.gateway.handlers")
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
    """Envía un texto dividiéndolo en fragmentos si excede 4000 caracteres con fallback seguro."""
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not msg:
        return

    chunks = split_long_message(text, max_length=4000)
    for chunk in chunks:
        try:
            await msg.reply_text(chunk, parse_mode=ParseMode.MARKDOWN)
        except BadRequest:
            try:
                await msg.reply_text(chunk, parse_mode=ParseMode.HTML)
            except BadRequest:
                await msg.reply_text(chunk, parse_mode=None)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Norberto</b> a su servicio.\n\n"
        "Asistente personal proactivo y autónomo activo en su equipo local.\n\n"
        "<b>Comandos disponibles:</b>\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /status — Diagnóstico del daemon, herramientas MCP y Obsidian\n"
        "• /clear — Reiniciar sesión y archivar contexto activo\n"
        "• /briefing — Solicitar resumen matutino (Fase 4)\n"
        "• /hevy — Consulta de entrenamientos y marcas (Fase 3)\n"
        "• /finance — Estado patrimonial y cartera (Fase 3)\n\n"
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
    norberto_ram_mb = mem_info.rss / (1024 * 1024)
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

    status_text = (
        "📊 <b>Estado del Sistema — Norberto</b>\n\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Modelo LLM:</b> <code>{llm_info}</code>\n"
        f"• <b>Herramientas MCP activas:</b> <code>{tool_count}</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{norberto_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro)\n"
        f"• <b>Fase actual:</b> <code>Fase 3 (MCP Client & Permission Gate)</code>"
    )

    reply_markup = None
    if not obsidian_online:
        # Añadir botón interactivo para levantar Obsidian
        keyboard = [
            [InlineKeyboardButton("🚀 Iniciar Obsidian en el escritorio", callback_data="start_obsidian")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(status_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /clear: Archiva el contexto de la sesión actual en memoria."""
    if not update.message or not update.effective_user:
        return

    db_path: Path = context.bot_data.get("db_path", Path("norberto.db"))
    session_id = str(update.effective_user.id)

    archived_count = await clear_history(db_path, session_id=session_id)
    await update.message.reply_text(
        f"🧹 <b>Contexto reiniciado con éxito.</b>\n"
        f"Se han archivado <code>{archived_count}</code> mensajes anteriores. Comenzamos una sesión limpia.",
        parse_mode=ParseMode.HTML,
    )


async def dispatch_approval_request(update: Update, action) -> None:
    """Genera el mensaje interactivo con inline keyboard para solicitar confirmación."""
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not msg:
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
                InlineKeyboardButton("🗑️ Proceder al borrado", callback_data=f"destr_step1:{action.id}"),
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
    if not update.message or not update.message.text:
        return

    orchestrator = context.bot_data.get("orchestrator")
    if not orchestrator:
        await update.message.reply_text(
            "⚠️ El orquestador de IA no está inicializado. Verifica la configuración de tu LLM."
        )
        return

    chat_id = update.effective_chat.id
    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    session_id = str(update.effective_user.id)
    try:
        result = await orchestrator.process_user_message(
            text=update.message.text,
            session_id=session_id,
        )

        if result.requires_approval:
            if result.text:
                await send_safe_reply(update, result.text)
            await dispatch_approval_request(update, result.pending_action)
        else:
            await send_safe_reply(update, result.text or "Entendido.")

    except Exception as e:
        logger.error("Error al procesar mensaje con el orquestador: %s", e, exc_info=True)
        await update.message.reply_text(
            f"⚠️ Ocurrió un error al procesar su solicitud: {e}"
        )


async def voice_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para notas de voz o archivos de audio enviados por el usuario."""
    if not update.message:
        return

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    transcriber = context.bot_data.get("transcriber")
    orchestrator = context.bot_data.get("orchestrator")

    if not transcriber:
        await update.message.reply_text(
            "⚠️ El transcriptor de voz local no está habilitado."
        )
        return

    chat_id = update.effective_chat.id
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
            user_text_with_tag = f"🎤 [Nota de voz transcrita]: {transcription}"
            result = await orchestrator.process_user_message(
                text=user_text_with_tag,
                session_id=session_id,
            )

            # Notificar transcripción
            await update.message.reply_text(
                f"🗣️ <i>\"{transcription}\"</i>",
                parse_mode=ParseMode.HTML,
            )

            if result.requires_approval:
                if result.text:
                    await send_safe_reply(update, result.text)
                await dispatch_approval_request(update, result.pending_action)
            else:
                await send_safe_reply(update, result.text or "Entendido.")
        else:
            await update.message.reply_text(
                f"🗣️ Transcripción:\n<i>\"{transcription}\"</i>",
                parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        logger.error("Error al procesar nota de voz: %s", e, exc_info=True)
        await update.message.reply_text(
            f"⚠️ Error al procesar la nota de voz: {e}"
        )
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

    # 2. Acciones del Permission Gate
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
        notification = await orchestrator.reject_action(action)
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
                InlineKeyboardButton("⚠️ Confirmar borrado definitivo", callback_data=f"destr_step2:{action.id}"),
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
