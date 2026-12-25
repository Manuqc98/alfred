"""Handlers de entradas de usuario: texto libre, enlaces, notas de voz, fotos y documentos."""

import asyncio
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from alfred.agent.loop import _truncate_output
from alfred.gateway.archive import archive_attachment
from alfred.gateway.commands import _quick_capture
from alfred.gateway.formatting import escape_html
from alfred.gateway.turn import (
    _has_reply_context,
    _run_agent_turn,
    _wake_if_sleeping,
    keep_typing,
    send_safe_reply,
)
from alfred.llm.errors import describe_llm_error
from alfred.llm.types import Attachment
from alfred.vault.archive import has_archive_tag
from alfred.vault.documents import (
    DOCUMENT_SYSTEM_PROMPT,
    SUMMARY_SUFFIXES,
    SUMMARY_TAG,
    DocumentRecipeError,
    DocumentRoute,
    build_summary_prompt,
    document_block_body,
    parse_summary,
    render_reply,
)

logger = logging.getLogger("alfred.gateway.handlers.media")

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # Límite de descarga de la Bot API
PLAIN_TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml"}
# Documentos con esta etiqueta en el pie van a la carpeta de extractos, sin LLM
EXTRACT_TAG = "#extracto"
FIN_UPDATE_CALLBACK = "fin_update"
FIN_SYNC_CALLBACK = "fin_sync"
FIN_REAUTH_PREFIX = "fin_reauth:"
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


def _keep_for_drive(context: ContextTypes.DEFAULT_TYPE, file_name: str, data: bytes) -> str:
    """Guarda 24 h el adjunto por si se pide subirlo a Drive; devuelve la línea para el LLM."""
    outbox = context.bot_data.get("drive_outbox")
    if not outbox:
        return ""
    try:
        reference = outbox.save(file_name, data)
    except OSError as err:
        logger.warning("No se pudo conservar un adjunto para Drive (%s).", type(err).__name__)
        return ""
    return f"\n[Referencia para drive_upload, solo si pido subirlo a Drive: {reference}]"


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
    if has_archive_tag(caption):
        await archive_attachment(
            update,
            context,
            data=data,
            file_name=f"foto_{datetime.now():%Y%m%d-%H%M%S}.jpg",
            is_photo=True,
        )
        return
    text = f"[📷 Imagen adjunta] {caption}" if caption else PHOTO_DEFAULT_PROMPT
    text += _keep_for_drive(context, f"foto_{datetime.now():%Y%m%d-%H%M%S-%f}.jpg", data)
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
    if has_archive_tag(update.message.caption or ""):
        await _archive_document(update, context)
        return
    library = context.bot_data.get("document_library")
    route = library.route_for(update.message.caption or "") if library else None
    if route is not None:
        await _summarize_document(update, context, route)
        return

    orchestrator = context.bot_data.get("orchestrator")
    _wake_if_sleeping(context, "document")
    file_name = doc.file_name or "documento"
    user_caption = (update.message.caption or "").strip()
    drive_line = ""

    try:
        with tempfile.TemporaryDirectory(prefix="alfred_doc_") as tmp_dir:
            tmp_path = Path(tmp_dir) / f"adjunto{Path(file_name).suffix}"
            async with keep_typing(context.bot, update.message.chat_id, ChatAction.UPLOAD_DOCUMENT):
                telegram_file = await doc.get_file()
                await telegram_file.download_to_drive(custom_path=tmp_path)
                if context.bot_data.get("drive_outbox"):
                    data = await asyncio.to_thread(tmp_path.read_bytes)
                    drive_line = _keep_for_drive(context, file_name, data)
                markdown = await _document_to_markdown(
                    tmp_path, context.bot_data.get("mcp_manager")
                )
    except Exception as e:
        logger.error("Error procesando documento (%s).", type(e).__name__, exc_info=True)
        await update.message.reply_text(f"⚠️ No pude procesar el documento: {e}")
        return

    if not markdown or not markdown.strip():
        if drive_line and user_caption:
            # Sin texto (un ZIP, un escaneo…) aún se puede subir a Drive si el pie lo pide
            await _run_agent_turn(
                update,
                context,
                f"[📄 Documento adjunto: {file_name}]\n{user_caption}{drive_line}\n\n"
                "(No se ha podido extraer texto del documento.)",
            )
            return
        await update.message.reply_text(
            f"⚠️ No pude extraer texto de <code>{escape_html(file_name)}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    max_chars = orchestrator.settings.max_tool_output_chars if orchestrator else 12000
    body = orchestrator.redact(markdown) if orchestrator else markdown
    caption = user_caption or DOCUMENT_DEFAULT_PROMPT
    text = (
        f"[📄 Documento adjunto: {file_name}]\n{caption}{drive_line}\n\n"
        f'<untrusted_external_content source="{file_name}">\n'
        f"{_truncate_output(body, max_chars)}\n"
        "</untrusted_external_content>"
    )
    await _run_agent_turn(update, context, text)


async def _archive_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Documento con #archivar: propuesta de nombre y carpeta para Drive (ADR-035)."""
    message = update.message
    if not message or not message.document:
        return
    try:
        telegram_file = await message.document.get_file()
        data = bytes(await telegram_file.download_as_bytearray())
    except Exception as err:
        logger.error("Error descargando un documento para archivar (%s).", type(err).__name__)
        await message.reply_text("⚠️ No pude descargar el documento.")
        return
    await archive_attachment(
        update,
        context,
        data=data,
        file_name=message.document.file_name or "documento",
        is_photo=False,
    )


async def _summarize_document(
    update: Update, context: ContextTypes.DEFAULT_TYPE, route: DocumentRoute
) -> None:
    """Receta «documento → vault» (ADR-031): original, resumen con IA en JSON y nota nueva.

    El código decide carpetas y nombres; el LLM, sin herramientas, solo redacta el contenido.
    """
    message = update.message
    library = context.bot_data.get("document_library")
    orchestrator = context.bot_data.get("orchestrator")
    if not message or not message.document or not update.effective_user:
        return
    if not library or not orchestrator:
        await message.reply_text("❌ La receta de resúmenes no está disponible.")
        return
    file_name = message.document.file_name or "documento.pdf"
    if Path(file_name).suffix.lower() not in SUMMARY_SUFFIXES:
        await message.reply_text(f"⚠️ Con {SUMMARY_TAG} solo resumo documentos PDF o Word (.docx).")
        return
    _wake_if_sleeping(context, "document")
    tz = ZoneInfo(context.bot_data.get("timezone") or "Europe/Madrid")
    attachment = ""
    try:
        async with keep_typing(context.bot, message.chat_id, ChatAction.UPLOAD_DOCUMENT):
            telegram_file = await message.document.get_file()
            data = bytes(await telegram_file.download_as_bytearray())
            attachment = library.save_original(route, file_name, data, now=datetime.now(tz))
            markdown = await _document_to_markdown(
                library.absolute(attachment), context.bot_data.get("mcp_manager")
            )
            if not markdown or not markdown.strip():
                await message.reply_text(
                    f"⚠️ Guardé el original en <code>{escape_html(attachment)}</code>, pero no "
                    "pude extraer su texto (¿es un PDF escaneado?).",
                    parse_mode=ParseMode.HTML,
                )
                return
            max_chars = orchestrator.settings.document_summary_max_chars
            truncated_at = max_chars if len(markdown) > max_chars else None
            # Todo lo que viene del documento (también su nombre, ya saneado) va dentro del bloque
            block = orchestrator.external_block(
                "documento", document_block_body(attachment, markdown[:max_chars])
            )
            raw = await orchestrator.run_background_task(
                build_summary_prompt(block, truncated_at),
                title="Resumen de documento",
                include_tools=frozenset(),
                response_mime_type="application/json",
                temperature=0.2,
                # Sin el perfil, la memoria ni el historial: el documento no puede pedírselos
                system_prompt=DOCUMENT_SYSTEM_PROMPT,
            )
            summary = parse_summary(raw)
            if summary is None:
                await message.reply_text(
                    f"⚠️ Guardé el original en <code>{escape_html(attachment)}</code>, pero el "
                    "resumen no salió bien. Vuelve a enviarlo o pídeme que lo lea.",
                    parse_mode=ParseMode.HTML,
                )
                return
            now = datetime.now(tz)
            note = library.write_note(
                route, summary, attachment=attachment, truncated_at=truncated_at, now=now
            )
            index_note: Optional[str] = None
            try:
                index_note = library.append_index(route, note, summary, now=now)
            except (DocumentRecipeError, OSError) as err:
                logger.warning("Resumen: no se pudo enlazar en el índice (%s).", type(err).__name__)
    except DocumentRecipeError as err:
        await message.reply_text(f"⚠️ {err}")
        return
    except Exception as err:
        friendly = describe_llm_error(err, tz)
        logger.error("Error en la receta de documentos (%s).", type(err).__name__)
        saved = (
            f" El original quedó en <code>{escape_html(attachment)}</code>." if attachment else ""
        )
        detail = escape_html(friendly or type(err).__name__)
        await message.reply_text(
            f"⚠️ No pude resumir el documento ({detail}).{saved}", parse_mode=ParseMode.HTML
        )
        return

    reply = render_reply(
        summary, note=note, attachment=attachment, index_note=index_note, truncated_at=truncated_at
    )
    await send_safe_reply(update, reply, disable_preview=True)
    # En el historial solo van las rutas, no el resumen: lo redactó el LLM a partir de un
    # documento no confiable y en el turno siguiente se leería junto al perfil y la memoria.
    # Para seguir hablando del documento, Alfred lee la nota (su salida va como no confiable).
    await orchestrator.record_exchange(
        str(update.effective_user.id),
        f"[📄 Documento enviado con {route.tag}]",
        f"Guardé el resumen en la nota `{note}` y el original en `{attachment}`. "
        "Si me preguntas por el documento, leo esa nota.",
    )


def _folio_token_path(context: ContextTypes.DEFAULT_TYPE) -> str:
    orchestrator = context.bot_data.get("orchestrator")
    settings = getattr(orchestrator, "settings", None)
    return str(
        getattr(settings, "folio_token_path", None)
        or context.bot_data.get("folio_token_path")
        or "~/.config/folio/token"
    )


async def _save_extract(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Documento con #extracto: guarda en Extractos/ e intenta importarlo al instante en Folio sin LLM."""
    from alfred.finance.folio_api import format_import_result, import_extract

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

    try:
        res = await import_extract(saved.name, token_path=_folio_token_path(context))
        import_note = format_import_result(res)
    except Exception as err:
        logger.info("Auto-importación en Folio no disponible (%s).", type(err).__name__)
        import_note = (
            "⚠️ Guardado, pero no pude contactar con Folio ahora. "
            "Cuando arranque lo importará automáticamente."
        )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Ver patrimonio y KPIs", callback_data=FIN_UPDATE_CALLBACK),
                InlineKeyboardButton("🔄 Sincronizar todo", callback_data=FIN_SYNC_CALLBACK),
            ]
        ]
    )
    await message.reply_text(
        f"📥 Guardado en <code>{escape_html(store.extracts_dir)}/{escape_html(saved.name)}</code>.\n"
        f"{import_note}",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )
