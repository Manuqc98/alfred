"""Handlers de entradas de usuario: texto libre, enlaces, notas de voz, fotos y documentos."""

import asyncio
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from alfred.agent.loop import _truncate_output
from alfred.gateway.commands import _quick_capture
from alfred.gateway.formatting import escape_html
from alfred.gateway.turn import (
    _has_reply_context,
    _run_agent_turn,
    _wake_if_sleeping,
    keep_typing,
)
from alfred.llm.types import Attachment

logger = logging.getLogger("alfred.gateway.handlers.media")

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # Límite de descarga de la Bot API
PLAIN_TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml"}
# Documentos con esta etiqueta en el pie van a la carpeta de extractos, sin LLM
EXTRACT_TAG = "#extracto"
FIN_UPDATE_CALLBACK = "fin_update"
_URL_ONLY = re.compile(r"^\s*(https?://\S+)\s*$")

LINK_PROMPT = (
    "[🔗 Enlace compartido para leer después] {url}\n"
    "1. Ábrelo con web_browse.\n"
    "2. Resume su contenido en 3 viñetas.\n"
    "3. Guárdalo con vault_append en la nota '{note}' con el formato "
    "`- [ ] [Título](url) — resumen de una línea`.\n"
    "4. Respóndeme con el título y las 3 viñetas."
)

PHOTO_DEFAULT_PROMPT = (
    "[📷 Imagen adjunta sin texto] Describe brevemente la imagen y propón la acción útil según "
    "su contenido: si es un ticket o factura, extrae comercio, fecha e importe y ofrece "
    "registrarlo con vault_append (#gasto); si es un cartel, invitación o captura con fecha, "
    "ofrece crear el evento en el calendario; si es una nota o pizarra, transcríbela y ofrece "
    "guardarla en el vault. Pregunta antes de guardar nada."
)

DOCUMENT_DEFAULT_PROMPT = (
    "Resume este documento en pocas líneas y pregúntame qué quiero hacer con él "
    "(guardarlo en el vault, extraer tareas o fechas, etc.)."
)


async def text_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para mensajes de texto libre: captura rápida, enlaces o conversación."""
    if (
        not update.message
        or not update.message.text
        or not update.effective_chat
        or not update.effective_user
    ):
        return

    _wake_if_sleeping(context, "message")
    text = update.message.text

    if text.startswith("+") and text[1:].strip():
        await _quick_capture(update, context, text[1:])
        return

    url_match = _URL_ONLY.match(text)
    if url_match and not _has_reply_context(update.message):
        note = context.bot_data.get("read_later_note", "03_Resources/Leer_despues.md")
        text = LINK_PROMPT.format(url=url_match.group(1), note=note)

    await _run_agent_turn(update, context, text)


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

    _wake_if_sleeping(context, "voice")

    with tempfile.NamedTemporaryFile(suffix=".oga", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        async with keep_typing(context.bot, update.effective_chat.id, ChatAction.RECORD_VOICE):
            telegram_file = await voice.get_file()
            await telegram_file.download_to_drive(custom_path=tmp_path)
            transcription = await transcriber.transcribe(tmp_path, language="es")

        if not transcription:
            await update.message.reply_text(
                "🎙️ No pude captar texto con suficiente claridad en el audio. ¿Podría repetirlo?"
            )
            return

        if orchestrator:
            await _run_agent_turn(update, context, f"🎤 [Nota de voz transcrita]: {transcription}")
        else:
            await update.message.reply_text(
                f'🗣️ Transcripción:\n<i>"{escape_html(transcription)}"</i>',
                parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        logger.error("Error al procesar nota de voz (%s).", type(e).__name__, exc_info=True)
        await update.message.reply_text(f"⚠️ Error al procesar la nota de voz: {e}")
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


async def photo_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para fotos: se envían al LLM multimodal junto al pie de foto."""
    if not update.message or not update.message.photo:
        return

    _wake_if_sleeping(context, "photo")
    try:
        telegram_file = await update.message.photo[-1].get_file()
        data = bytes(await telegram_file.download_as_bytearray())
    except Exception as e:
        logger.error("Error descargando la foto (%s).", type(e).__name__)
        await update.message.reply_text(f"⚠️ No pude descargar la imagen: {e}")
        return

    caption = (update.message.caption or "").strip()
    text = f"[📷 Imagen adjunta] {caption}" if caption else PHOTO_DEFAULT_PROMPT
    await _run_agent_turn(
        update, context, text, attachments=[Attachment(mime_type="image/jpeg", data=data)]
    )


async def _document_to_markdown(path: Path, mcp_manager: Any) -> Optional[str]:
    """Extrae el texto de un documento: lectura directa sin bloquear el loop o markitdown (MCP)."""
    if path.suffix.lower() in PLAIN_TEXT_SUFFIXES:
        return await asyncio.to_thread(path.read_text, encoding="utf-8", errors="ignore")
    if not mcp_manager:
        return None
    try:
        return await mcp_manager.call_tool("convert_to_markdown", {"uri": path.as_uri()})
    except Exception as e:
        logger.error("Error convirtiendo documento con markitdown (%s).", type(e).__name__)
        return None


async def document_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para documentos (PDF, Office, texto): se convierten a Markdown y se analizan."""
    if not update.message or not update.message.document:
        return

    doc = update.message.document
    if doc.file_size and doc.file_size > MAX_DOCUMENT_BYTES:
        await update.message.reply_text("⚠️ El documento supera los 20 MB que permite Telegram.")
        return
    if EXTRACT_TAG in (update.message.caption or "").lower():
        await _save_extract(update, context)
        return

    orchestrator = context.bot_data.get("orchestrator")
    _wake_if_sleeping(context, "document")
    file_name = doc.file_name or "documento"

    try:
        with tempfile.TemporaryDirectory(prefix="alfred_doc_") as tmp_dir:
            tmp_path = Path(tmp_dir) / f"adjunto{Path(file_name).suffix}"
            async with keep_typing(context.bot, update.message.chat_id, ChatAction.UPLOAD_DOCUMENT):
                telegram_file = await doc.get_file()
                await telegram_file.download_to_drive(custom_path=tmp_path)
                markdown = await _document_to_markdown(
                    tmp_path, context.bot_data.get("mcp_manager")
                )
    except Exception as e:
        logger.error("Error procesando documento (%s).", type(e).__name__, exc_info=True)
        await update.message.reply_text(f"⚠️ No pude procesar el documento: {e}")
        return

    if not markdown or not markdown.strip():
        await update.message.reply_text(
            f"⚠️ No pude extraer texto de <code>{escape_html(file_name)}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    max_chars = orchestrator.settings.max_tool_output_chars if orchestrator else 12000
    body = orchestrator.redact(markdown) if orchestrator else markdown
    caption = (update.message.caption or "").strip() or DOCUMENT_DEFAULT_PROMPT
    text = (
        f"[📄 Documento adjunto: {file_name}]\n{caption}\n\n"
        f'<untrusted_external_content source="{file_name}">\n'
        f"{_truncate_output(body, max_chars)}\n"
        "</untrusted_external_content>"
    )
    await _run_agent_turn(update, context, text)


async def _save_extract(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Documento con #extracto: se guarda tal cual en la carpeta de extractos, sin LLM."""
    message = update.message
    store = context.bot_data.get("extract_store")
    if not message or not message.document:
        return
    if not store:
        await message.reply_text("❌ La carpeta de extractos no está configurada.")
        return
    file_name = message.document.file_name or "extracto"
    try:
        telegram_file = await message.document.get_file()
        data = bytes(await telegram_file.download_as_bytearray())
        saved = store.save(file_name, data)
    except ValueError as err:
        await message.reply_text(f"⚠️ {err}")
        return
    except Exception as err:
        logger.error("Error guardando un extracto (%s).", type(err).__name__)
        await message.reply_text(f"⚠️ No pude guardar el extracto: {err}")
        return
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("📊 Actualizar patrimonio", callback_data=FIN_UPDATE_CALLBACK)]]
    )
    await message.reply_text(
        f"📥 Guardado en <code>{escape_html(store.extracts_dir)}/{escape_html(saved.name)}</code>.\n"
        "Cuando hayas enviado todos, pulsa el botón para importarlos con IBKR y los bancos.",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )
