"""Receta «documento → Drive» (`#archivar`, ADR-035): propuesta con botones y subida confirmada."""

import asyncio
import logging
import re
import tempfile
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, List, Optional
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
    CATEGORIES,
    MAX_INLINE_BYTES,
    MAX_TEXT_CHARS,
    ArchiveProposal,
    ArchiveRegistry,
    PendingArchive,
    archive_index_line,
    archive_suffix,
    build_archive_prompt,
    drive_link,
    due_line,
    fallback_proposal,
    parse_archive,
    with_category,
)

logger = logging.getLogger("alfred.gateway.archive")

ACTION_UPLOAD = "up"
ACTION_UPLOAD_AND_DUE = "due"
ACTION_DUPLICATE = "dup"
ACTION_CANCEL = "no"
ACTION_CATEGORY_MENU = "cat"
ACTION_SET_CATEGORY = "set-"  # «set-<clave>»
ACTION_TOGGLE_ANNUAL = "yr"
_ACTIONS = frozenset({ACTION_UPLOAD, ACTION_UPLOAD_AND_DUE, ACTION_DUPLICATE, ACTION_CANCEL})
# Puente Gmail → #archivar (ADR-041): `gmatt:<message_id>:<part_id>`
GMAIL_ATTACHMENT_PREFIX = "gmatt:"
GMAIL_MESSAGE_ID = re.compile(r"^[0-9a-f]{8,32}$")
GMAIL_PART_ID = re.compile(r"^\d+(\.\d+){0,4}$")
GMAIL_STAGE_TOOL = "gmail_stage_attachment"
MAX_GMAIL_BYTES = 20 * 1024 * 1024
Send = Callable[..., Awaitable[Any]]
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
        yearly = " · cada año" if proposal.annual else ""
        lines.append(
            f"📅 Vence el {proposal.due:%d/%m/%Y}: «{escape_html(proposal.due_title)}»{yearly}"
        )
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
    options = [button("🗂️ Cambiar carpeta", ACTION_CATEGORY_MENU)]
    if item.proposal.due:
        label = "🔁 Anual: sí" if item.proposal.annual else "🔁 Anual: no"
        options.append(button(label, ACTION_TOGGLE_ANNUAL))
    rows.append(options)
    rows.append([button("❌ Cancelar", ACTION_CANCEL)])
    return InlineKeyboardMarkup(rows)


def _category_keyboard(item: PendingArchive) -> InlineKeyboardMarkup:
    """Las 10 carpetas de la lista cerrada, de dos en dos, y «Volver» a la propuesta."""
    buttons = [
        InlineKeyboardButton(
            f"{'✅ ' if key == item.proposal.category else ''}{folder}",
            callback_data=f"{ARCHIVE_CALLBACK_PREFIX}{ACTION_SET_CATEGORY}{key}:{item.id}",
        )
        for key, (folder, _) in CATEGORIES.items()
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append(
        [
            InlineKeyboardButton(
                "↩️ Volver",
                callback_data=(
                    f"{ARCHIVE_CALLBACK_PREFIX}{ACTION_SET_CATEGORY}{item.proposal.category}:"
                    f"{item.id}"
                ),
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def propose_archive(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
    send: Send,
    data: bytes,
    file_name: str,
    is_photo: bool,
) -> None:
    """Núcleo de la receta: propone nombre y carpeta, guarda la copia y pide confirmación.

    No depende de `update.message`: `send(text, **kwargs)` responde donde toque (el mensaje del
    usuario o el chat, desde un botón). Nunca sube nada: eso solo lo hace el botón «☁️ Subir».
    """
    outbox = context.bot_data.get("drive_outbox")
    mcp_manager = context.bot_data.get("mcp_manager")
    if not outbox or not mcp_manager or not mcp_manager.has_tool(DRIVE_UPLOAD_TOOL):
        await send("❌ Google Drive no está disponible ahora mismo.")
        return
    suffix = archive_suffix(file_name)
    if suffix is None:
        allowed = ", ".join(sorted(ARCHIVE_SUFFIXES))
        await send(f"⚠️ Con #archivar solo archivo estos tipos: {allowed}.")
        return
    _wake_if_sleeping(context, "document")
    async with keep_typing(context.bot, chat_id, ChatAction.UPLOAD_DOCUMENT):
        proposal = await _propose(context, data, file_name, suffix, is_photo)
        try:
            reference = await asyncio.to_thread(outbox.save, proposal.file_name, data)
        except OSError as err:
            logger.error("Archivar: no se pudo guardar el adjunto (%s).", type(err).__name__)
            await send("⚠️ No pude preparar el documento para subirlo.")
            return
    # La tarjeta enseña el nombre con el que quedó guardado, que es el que se sube
    proposal = replace(proposal, file_name=reference.partition("/")[2] or proposal.file_name)
    item = _registry(context).register(user_id, reference, proposal)
    await send(_card(proposal), parse_mode=ParseMode.HTML, reply_markup=_keyboard(item))


async def archive_attachment(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    data: bytes,
    file_name: str,
    is_photo: bool,
) -> None:
    """Adjunto de Telegram con `#archivar`: entra en la receta respondiendo a ese mensaje."""
    message = update.message
    if not message or not update.effective_user:
        return
    await propose_archive(
        context,
        user_id=update.effective_user.id,
        chat_id=message.chat_id,
        send=message.reply_text,
        data=data,
        file_name=file_name,
        is_photo=is_photo,
    )


async def handle_gmail_attachment_callback(
    query: Any, context: ContextTypes.DEFAULT_TYPE, data: str
) -> None:
    """Botón «🗂️ Archivar» de un aviso de correo (ADR-041): copia el adjunto y lo propone.

    Copiar el adjunto a la bandeja de Drive (`gmail_stage_attachment`) es la confirmación del
    usuario de esta herramienta `confirm`; subirlo a Drive sigue pidiendo el botón «☁️ Subir».
    """
    message_id, _, part_id = data[len(GMAIL_ATTACHMENT_PREFIX) :].partition(":")
    if not GMAIL_MESSAGE_ID.fullmatch(message_id) or not GMAIL_PART_ID.fullmatch(part_id):
        return
    user_id = query.from_user.id if getattr(query, "from_user", None) else 0
    chat = getattr(query, "message", None)
    chat_id = chat.chat_id if chat is not None else context.bot_data.get("allowed_user_id")
    if not user_id or not chat_id:
        return

    async def send(text: str, **kwargs: Any) -> Any:
        return await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)

    mcp_manager = context.bot_data.get("mcp_manager")
    outbox = context.bot_data.get("drive_outbox")
    if not mcp_manager or not outbox or not mcp_manager.has_tool(GMAIL_STAGE_TOOL):
        await send("❌ No puedo leer adjuntos de Gmail ahora mismo.")
        return
    try:
        staged = await mcp_manager.call_json(
            GMAIL_STAGE_TOOL, {"message_id": message_id, "part_id": part_id}
        )
        if staged.get("status") != "staged":
            raise ValueError("respuesta inesperada")
        path = outbox.path_for(str(staged.get("reference") or ""))
        # shortcut: la propuesta vuelve a guardar estos bytes en la carpeta de salida, así que el
        # adjunto queda dos veces hasta la purga de 24 h (complejidad sencilla: reutilizar la
        # referencia de Gmail en la propuesta)
        content = await asyncio.to_thread(path.read_bytes)
    except Exception as err:
        logger.warning(
            "Archivar desde Gmail: no se pudo copiar el adjunto (%s).", type(err).__name__
        )
        await send("⚠️ No pude descargar ese adjunto del correo.")
        return
    if len(content) > MAX_GMAIL_BYTES:
        await send("⚠️ El adjunto pasa de 20 MB: no lo archivo.")
        return
    await propose_archive(
        context,
        user_id=user_id,
        chat_id=int(chat_id),
        send=send,
        data=content,
        file_name=path.name,
        is_photo=False,
    )


def _append_index(context: ContextTypes.DEFAULT_TYPE, proposal: ArchiveProposal, link: str) -> None:
    """Línea en el índice `ARCHIVE_INDEX_NOTE` tras una subida confirmada (si está activo)."""
    writer = context.bot_data.get("vault_writer")
    if writer is None or not getattr(writer, "archive_index_note", ""):
        return
    try:
        writer.append_archive_index(
            archive_index_line(datetime.now(_tz(context)).date(), proposal, link)
        )
    except (OSError, ValueError) as err:
        logger.warning("Archivar: no se pudo actualizar el índice (%s).", type(err).__name__)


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
        added = memory.add_due_date(due_line(proposal.due, proposal.due_title, proposal.annual))
    except (OSError, ValueError) as err:
        logger.warning("Archivar: no se pudo apuntar el vencimiento (%s).", type(err).__name__)
        return "⚠️ No pude apuntar el vencimiento en VENCIMIENTOS.md."
    when = f"{proposal.due:%d/%m/%Y}"
    if added:
        return f"📅 Vencimiento apuntado para el {when}: te avisaré con antelación."
    return f"📅 El vencimiento del {when} ya estaba apuntado."


async def _edit_proposal(
    query: Any, context: ContextTypes.DEFAULT_TYPE, action: str, item_id: str, user_id: int
) -> None:
    """Cambia la carpeta o el «anual» de una propuesta sin consumirla y vuelve a pintarla."""
    item = _registry(context).peek(item_id, user_id)
    if item is None:
        await query.edit_message_text(EXPIRED_TEXT)
        return
    if action.startswith(ACTION_SET_CATEGORY) and (
        action[len(ACTION_SET_CATEGORY) :] not in CATEGORIES
    ):
        return  # Clave fuera de la lista cerrada: ni se edita el mensaje ni la propuesta
    if action == ACTION_CATEGORY_MENU:
        await query.edit_message_text(
            f"{_card(item.proposal)}\n\n🗂️ <b>Elige la carpeta:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_category_keyboard(item),
        )
        return
    if action == ACTION_TOGGLE_ANNUAL:
        if item.proposal.due:
            item.proposal = replace(item.proposal, annual=not item.proposal.annual)
    else:
        item.proposal = with_category(item.proposal, action[len(ACTION_SET_CATEGORY) :])
    await query.edit_message_text(
        _card(item.proposal), parse_mode=ParseMode.HTML, reply_markup=_keyboard(item)
    )


async def handle_archive_callback(
    query: Any, context: ContextTypes.DEFAULT_TYPE, data: str
) -> None:
    """Botones de la propuesta: subir, subir y apuntar el vencimiento, otra copia, cancelar,
    cambiar la carpeta o marcar el vencimiento como anual."""
    action, _, item_id = data[len(ARCHIVE_CALLBACK_PREFIX) :].partition(":")
    user_id = query.from_user.id if query.from_user else 0
    if (
        action == ACTION_CATEGORY_MENU
        or action == ACTION_TOGGLE_ANNUAL
        or action.startswith(ACTION_SET_CATEGORY)
    ):
        await _edit_proposal(query, context, action, item_id, user_id)
        return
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
    link = drive_link(uploaded.get("link"))
    if link:
        lines.append(f'<a href="{escape_html(link)}">Abrir en Drive</a>')
    _append_index(context, proposal, link)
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
