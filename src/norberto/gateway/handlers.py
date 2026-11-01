"""Handlers de comandos y mensajes para el Gateway de Telegram."""

import logging
import os
import socket
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psutil
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from norberto.gateway.formatting import split_long_message
from norberto.memory.db import clear_history

logger = logging.getLogger("norberto.gateway.handlers")
START_TIME = time.time()


def check_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Comprueba rápidamente si un puerto TCP está abierto (para Obsidian REST API)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ConnectionRefusedError, TimeoutError):
        return False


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
    """Envía un texto dividiéndolo en fragmentos si excede 4096 caracteres con fallback seguro."""
    if not update.message:
        return

    chunks = split_long_message(text, max_length=4000)
    for chunk in chunks:
        try:
            # Intento de envío en Markdown
            await update.message.reply_text(chunk, parse_mode=ParseMode.MARKDOWN)
        except BadRequest:
            try:
                # Intento de envío en HTML
                await update.message.reply_text(chunk, parse_mode=ParseMode.HTML)
            except BadRequest:
                # Fallback definitivo en texto plano para garantizar entrega
                await update.message.reply_text(chunk, parse_mode=None)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Norberto</b> a su servicio.\n\n"
        "Asistente personal proactivo y autónomo activo en su equipo local.\n\n"
        "<b>Comandos disponibles:</b>\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /status — Diagnóstico del daemon, memoria y Obsidian\n"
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
    """Comando /status: Diagnóstico de recursos, uptime y servicios vinculados."""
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

    obsidian_host = context.bot_data.get("obsidian_host", "127.0.0.1")
    obsidian_port = context.bot_data.get("obsidian_port", 27124)
    obsidian_online = check_port_open(obsidian_host, obsidian_port)
    obsidian_status = (
        "🟢 En ejecución (REST API lista)"
        if obsidian_online
        else "🟡 Inactivo / Cerrado (vault directo OK)"
    )

    llm_info = context.bot_data.get("llm_model", "gemini-2.5-flash")

    status_text = (
        "📊 <b>Estado del Sistema — Norberto</b>\n\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Modelo LLM:</b> <code>{llm_info}</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{norberto_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro)\n"
        f"• <b>Fase actual:</b> <code>Fase 2 (LLM, Memoria 50-100 turnos y Voz)</code>"
    )

    await update.message.reply_text(status_text, parse_mode=ParseMode.HTML)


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
        reply_text = await orchestrator.process_user_message(
            text=update.message.text,
            session_id=session_id,
        )
        await send_safe_reply(update, reply_text)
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
    # Indicar visualmente que se está procesando audio
    await context.bot.send_chat_action(
        chat_id=chat_id,
        action=ChatAction.RECORD_VOICE,
    )

    with tempfile.NamedTemporaryFile(suffix=".oga", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        telegram_file = await voice.get_file()
        await telegram_file.download_to_drive(custom_path=tmp_path)

        # Transcripción local mediante Faster-Whisper
        transcription = await transcriber.transcribe(tmp_path, language="es")
        if not transcription:
            await update.message.reply_text(
                "🎙️ No pude captar texto con suficiente claridad en el audio. ¿Podría repetirlo?"
            )
            return

        # Notificar transcripción breve y pasar al LLM
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

        if orchestrator:
            session_id = str(update.effective_user.id)
            user_text_with_tag = f"🎤 [Nota de voz transcrita]: {transcription}"
            reply_text = await orchestrator.process_user_message(
                text=user_text_with_tag,
                session_id=session_id,
            )
            # Enviar transcripción + respuesta
            full_reply = f"🗣️ <i>\"{transcription}\"</i>\n\n{reply_text}"
            await send_safe_reply(update, full_reply)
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
