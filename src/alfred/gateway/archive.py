"""Receta «documento → Drive» (`#archivar`, ADR-035): propuesta con botones y subida confirmada."""

import asyncio
import logging
import tempfile
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from alfred.gateway.formatting import escape_html
from alfred.gateway.turn import _wake_if_sleeping, keep_typing
from alfred.llm.types import Attachment
from alfred.mcp.client import DRIVE_UPLOAD_TOOL
from alfred.vault.archive import (
    ARCHIVE_CALLBACK_PREFIX,
    ARCHIVE_SUFFIXES,
    ARCHIVE_SYSTEM_PROMPT,
    MAX_INLINE_BYTES,
    MAX_TEXT_CHARS,
    ArchiveProposal,
    ArchiveRegistry,
    PendingArchive,
    archive_suffix,
    build_archive_prompt,
    due_line,
    fallback_proposal,
    parse_archive,
)

logger = logging.getLogger("alfred.gateway.archive")

ACTION_UPLOAD = "up"
ACTION_UPLOAD_AND_DUE = "due"
ACTION_DUPLICATE = "dup"
ACTION_CANCEL = "no"
_ACTIONS = frozenset({ACTION_UPLOAD, ACTION_UPLOAD_AND_DUE, ACTION_DUPLICATE, ACTION_CANCEL})
_PLAIN_TEXT_SUFFIXES = frozenset({".txt", ".csv"})
HANDLED_TEXT = "ℹ️ Esa propuesta ya está atendida: mira el mensaje anterior o tu Drive."
EXPIRED_TEXT = "⌛ Esta propuesta ha caducado. Vuelve a enviar el documento con #archivar."


def _tz(context: ContextTypes.DEFAULT_TYPE) -> ZoneInfo:
    return ZoneInfo(context.bot_data.get("timezone") or "Europe/Madrid")


def _registry(context: ContextTypes.DEFAULT_TYPE) -> ArchiveRegistry:
    registry = context.bot_data.get("archive_registry")
    if registry is None:
        registry = context.bot_data["archive_registry"] = ArchiveRegistry()
    return registry


async def _extract_text(data: bytes, suffix: str, mcp_manager: Any) -> Optional[str]:
    """Texto del documento: lectura directa (txt, csv) o markitdown.

    Devuelve "" si la conversión funciona y no hay texto (un escaneo), y None si la conversión
    falla: en ese caso no se sabe qué lleva el fichero y no se envía al LLM.
    """
    if suffix in _PLAIN_TEXT_SUFFIXES:
        return data.decode("utf-8", errors="ignore")
    if not mcp_manager:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="alfred_arch_") as tmp_dir:
            path = Path(tmp_dir) / f"adjunto{suffix}"
            await asyncio.to_thread(path.write_bytes, data)
            return str(await mcp_manager.call_tool("convert_to_markdown", {"uri": path.as_uri()}))
    except Exception as err:
        logger.warning("Archivar: no se pudo convertir el documento (%s).", type(err).__name__)
        return None


async def _propose(
    context: ContextTypes.DEFAULT_TYPE, data: bytes, file_name: str, suffix: str, is_photo: bool
) -> ArchiveProposal:
    """Pide los datos al LLM (sin herramientas) y devuelve la propuesta validada o la de respaldo."""
    today = datetime.now(_tz(context)).date()
    orchestrator = context.bot_data.get("orchestrator")
    if not orchestrator:
        return fallback_proposal(file_name, suffix, today)

    block: Optional[str] = None
    attachments: Optional[List[Attachment]] = None
    text: Optional[str] = ""
    if not is_photo:
        text = await _extract_text(data, suffix, context.bot_data.get("mcp_manager"))
    if text is None:
        # Sin conversión no se puede enmascarar (invariante 4): el fichero no va al LLM
        return fallback_proposal(file_name, suffix, today)
    if text.strip():
        block = orchestrator.external_block("documento", text[:MAX_TEXT_CHARS])
    else:
        # Una foto o un documento sin texto (escaneo): solo así viaja como adjunto, sin enmascarar
        mime = ARCHIVE_SUFFIXES.get(suffix)
        if not mime or len(data) > MAX_INLINE_BYTES:
            return fallback_proposal(file_name, suffix, today)
        attachments = [Attachment(mime_type=mime, data=data)]
    try:
        raw = await orchestrator.run_background_task(
            build_archive_prompt(block),
            title="Archivar documento",
            include_tools=frozenset(),
            response_mime_type="application/json",
            temperature=0.0,
            # Sin perfil, memoria ni historial: el documento no puede pedírselos
            system_prompt=ARCHIVE_SYSTEM_PROMPT,
            attachments=attachments,
        )
    except Exception as err:
        logger.warning("Archivar: el LLM no respondió (%s).", type(err).__name__)
        return fallback_proposal(file_name, suffix, today)
    return parse_archive(raw, original_name=file_name, suffix=suffix, today=today)


def _card(proposal: ArchiveProposal) -> str:
    lines = [
        "🗂️ <b>Archivar en Google Drive</b>",
        f"Nombre: <code>{escape_html(proposal.file_name)}</code>",
        f"Carpeta: <code>Alfred/{escape_html(proposal.folder)}</code>",
    ]
    if proposal.amount:
        lines.append(f"Importe: {escape_html(proposal.amount)}")
    if proposal.due:
        lines.append(f"📅 Vence el {proposal.due:%d/%m/%Y}: «{escape_html(proposal.due_title)}»")
    if not proposal.from_llm:
        lines.append("<i>No pude leer sus datos: propongo el nombre original.</i>")
    lines.append("\nNo subo nada hasta que lo confirmes.")
    return "\n".join(lines)


def _keyboard(item: PendingArchive) -> InlineKeyboardMarkup:
    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            label, callback_data=f"{ARCHIVE_CALLBACK_PREFIX}{action}:{item.id}"
        )

    rows = [[button("☁️ Subir", ACTION_UPLOAD)]]
    if item.proposal.due:
        rows.append([button("☁️ Subir y apuntar el vencimiento", ACTION_UPLOAD_AND_DUE)])
    rows.append([button("❌ Cancelar", ACTION_CANCEL)])
    return InlineKeyboardMarkup(rows)


async def archive_attachment(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    data: bytes,
    file_name: str,
    is_photo: bool,
) -> None:
    """Guarda el adjunto con el nombre propuesto en la bandeja de Drive y pide confirmación."""
    message = update.message
    outbox = context.bot_data.get("drive_outbox")
    mcp_manager = context.bot_data.get("mcp_manager")
    if not message or not update.effective_user:
        return
    if not outbox or not mcp_manager or not mcp_manager.has_tool(DRIVE_UPLOAD_TOOL):
        await message.reply_text("❌ Google Drive no está disponible ahora mismo.")
        return
    suffix = archive_suffix(file_name)
    if suffix is None:
        allowed = ", ".join(sorted(ARCHIVE_SUFFIXES))
        await message.reply_text(f"⚠️ Con #archivar solo archivo estos tipos: {allowed}.")
        return
    _wake_if_sleeping(context, "document")
    async with keep_typing(context.bot, message.chat_id, ChatAction.UPLOAD_DOCUMENT):
        proposal = await _propose(context, data, file_name, suffix, is_photo)
        try:
            reference = await asyncio.to_thread(outbox.save, proposal.file_name, data)
        except OSError as err:
            logger.error("Archivar: no se pudo guardar el adjunto (%s).", type(err).__name__)
            await message.reply_text("⚠️ No pude preparar el documento para subirlo.")
            return
    # La tarjeta enseña el nombre con el que quedó guardado, que es el que se sube
    proposal = replace(proposal, file_name=reference.partition("/")[2] or proposal.file_name)
    item = _registry(context).register(update.effective_user.id, reference, proposal)
    await message.reply_text(
        _card(proposal), parse_mode=ParseMode.HTML, reply_markup=_keyboard(item)
    )


async def _record(context: ContextTypes.DEFAULT_TYPE, user_id: int, text: str) -> None:
    orchestrator = context.bot_data.get("orchestrator")
    if orchestrator:
        await orchestrator.record_exchange(
            str(user_id), "[🗂️ Documento enviado con #archivar]", text
        )


def _add_due(context: ContextTypes.DEFAULT_TYPE, proposal: ArchiveProposal) -> str:
    """Apunta el vencimiento y devuelve la línea de resultado para el usuario."""
    orchestrator = context.bot_data.get("orchestrator")
    memory = getattr(orchestrator, "long_term_memory", None)
    if not memory or not proposal.due:
        return "⚠️ No pude apuntar el vencimiento: la memoria del vault no está disponible."
    try:
        added = memory.add_due_date(due_line(proposal.due, proposal.due_title))
    except (OSError, ValueError) as err:
        logger.warning("Archivar: no se pudo apuntar el vencimiento (%s).", type(err).__name__)
        return "⚠️ No pude apuntar el vencimiento en VENCIMIENTOS.md."
    when = f"{proposal.due:%d/%m/%Y}"
    if added:
        return f"📅 Vencimiento apuntado para el {when}: te avisaré con antelación."
    return f"📅 El vencimiento del {when} ya estaba apuntado."


async def handle_archive_callback(
    query: Any, context: ContextTypes.DEFAULT_TYPE, data: str
) -> None:
    """Botones de la propuesta: subir, subir y apuntar el vencimiento, otra copia o cancelar."""
    action, _, item_id = data[len(ARCHIVE_CALLBACK_PREFIX) :].partition(":")
    user_id = query.from_user.id if query.from_user else 0
    if action not in _ACTIONS:
        return
    registry = _registry(context)
    item = registry.pop(item_id, user_id)
    if item is None:
        # Una segunda pulsación sobre una propuesta ya atendida no pisa su resultado
        if not registry.was_handled(item_id):
            await query.edit_message_text(EXPIRED_TEXT)
        elif getattr(query, "message", None) is not None:
            with suppress(Exception):
                await query.message.reply_text(HANDLED_TEXT)
        return
    proposal = item.proposal
    name_html = f"<code>{escape_html(proposal.file_name)}</code>"
    if action == ACTION_CANCEL:
        await query.edit_message_text(
            f"❌ Cancelado: no he subido {name_html}.", parse_mode=ParseMode.HTML
        )
        return

    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await query.edit_message_text("❌ Google Drive no está disponible ahora mismo.")
        return
    with suppress(Exception):  # Si Telegram no deja editar, la subida sigue igualmente
        await query.edit_message_text(f"⏳ Subiendo {name_html}…", parse_mode=ParseMode.HTML)
    try:
        result = await mcp_manager.call_json(
            DRIVE_UPLOAD_TOOL,
            {
                "source": item.reference,
                "folder": proposal.folder,
                "allow_duplicate": action == ACTION_DUPLICATE,
            },
        )
    except Exception as err:
        logger.error("Archivar: la subida a Drive falló (%s).", type(err).__name__)
        await query.edit_message_text(
            f"⚠️ No pude subir {name_html} a Drive. Compruébalo antes de reintentar: si tardó "
            "demasiado, puede completarse sola.",
            parse_mode=ParseMode.HTML,
        )
        return

    status = result.get("status")
    target = f"Alfred/{proposal.folder}"
    if status == "already_exists":
        item.want_due = item.want_due or action == ACTION_UPLOAD_AND_DUE
        _registry(context).restore(item)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "☁️ Subir otra copia",
                        callback_data=f"{ARCHIVE_CALLBACK_PREFIX}{ACTION_DUPLICATE}:{item.id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Cancelar",
                        callback_data=f"{ARCHIVE_CALLBACK_PREFIX}{ACTION_CANCEL}:{item.id}",
                    ),
                ]
            ]
        )
        await query.edit_message_text(
            f"ℹ️ Ya hay un fichero {name_html} en <code>{escape_html(target)}</code>. "
            "No he subido nada.",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return
    uploaded = result.get("file")
    if status != "uploaded" or not isinstance(uploaded, dict):
        detail = escape_html(str(result.get("error") or "respuesta inesperada")[:200])
        await query.edit_message_text(
            f"⚠️ Drive no aceptó {name_html}: {detail}", parse_mode=ParseMode.HTML
        )
        return

    lines = [f"✅ Subido a Drive: {name_html} en <code>{escape_html(target)}</code>."]
    link = str(uploaded.get("link") or "")
    if link.startswith("https://drive.google.com/") and not any(c in link for c in "\"'<> \n"):
        lines.append(f'<a href="{escape_html(link)}">Abrir en Drive</a>')
    # Al historial solo va la carpeta: el nombre sale de un documento que no es de fiar
    record = f"Subí a Drive un documento con #archivar, a la carpeta «{target}»."
    if (action == ACTION_UPLOAD_AND_DUE or item.want_due) and proposal.due:
        due_note = _add_due(context, proposal)
        lines.append(due_note)
        if due_note.startswith("📅"):
            record += f" Vencimiento del {proposal.due:%d/%m/%Y} apuntado en VENCIMIENTOS.md."
    try:
        await query.edit_message_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except Exception as err:
        logger.warning("Archivar: no se pudo editar el mensaje final (%s).", type(err).__name__)
    await _record(context, user_id, record)
