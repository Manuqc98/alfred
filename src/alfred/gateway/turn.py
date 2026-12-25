"""Utilidades compartidas de turno conversacional, entrega segura, citas y aprobaciones."""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from alfred.agent.loop import ProcessResult, _truncate_output
from alfred.gateway.formatting import (
    escape_html,
    markdown_to_telegram_html,
    split_long_message,
    strip_html_tags,
)
from alfred.llm.errors import describe_llm_error
from alfred.llm.types import Attachment
from alfred.security.actions import describe_supervised_action
from alfred.security.permissions import PermissionLevel

logger = logging.getLogger("alfred.gateway.handlers.turn")
START_TIME = time.time()

MEM_UNDO_PREFIX = "mem_undo:"
# Más largo que esto, el texto previo a una confirmación se envía aparte (límite de 4096)
MAX_APPROVAL_INTRO_CHARS = 2000
MAX_REPLY_CONTEXT_CHARS = 4000

# Etiquetas de progreso: primero nombres exactos, después prefijos
_PROGRESS_LABELS = [
    ("vault_append", "✍️ Guardando en el vault…"),
    ("conversation_search", "🗂️ Buscando en conversaciones pasadas…"),
    ("memory_", "🧠 Actualizando mi memoria…"),
    ("schedule_", "⏰ Gestionando recordatorios…"),
    ("vault_", "🔎 Consultando el vault…"),
    ("obsidian_", "🔎 Consultando Obsidian…"),
    ("gcal_", "📅 Consultando el calendario…"),
    ("gtasks_", "✅ Revisando tareas…"),
    ("gmail_", "📧 Consultando el correo…"),
    ("hevy_", "🏋️ Consultando Hevy…"),
    ("ledger_", "📈 Consultando finanzas…"),
    ("drive_", "📁 Consultando Google Drive…"),
    ("books_", "📚 Consultando la biblioteca…"),
    ("letterboxd_", "🎬 Consultando Letterboxd…"),
    ("termo_", "🚿 Consultando el termo…"),
    ("pvpc_", "⚡ Consultando tarifas PVPC…"),
    ("web_search", "🌐 Buscando en internet…"),
    ("web_browse", "🌐 Leyendo la página web…"),
    ("convert_to_markdown", "📄 Convirtiendo documento…"),
]


def describe_health_age(received_at: Optional[str], now: Optional[datetime] = None) -> str:
    """Antigüedad de los últimos datos del reloj para /status."""
    if not received_at:
        return "⏳ Sin datos todavía"
    try:
        moment = datetime.fromisoformat(received_at)
    except ValueError:
        return "⏳ Sin datos todavía"
    minutes = int(((now or datetime.now(timezone.utc)) - moment).total_seconds() // 60)
    if minutes < 60:
        age = f"{max(minutes, 0)} min"
    elif minutes < 48 * 60:
        age = f"{minutes // 60} h"
    else:
        age = f"{minutes // 1440} días"
    icon = "✅" if minutes < 36 * 60 else "⚠️"
    return f"{icon} Últimos datos del reloj hace {age}"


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


def progress_label(tool_name: str) -> str:
    for key, label in _PROGRESS_LABELS:
        if tool_name == key or tool_name.startswith(key):
            return label
    return f"⚙️ Ejecutando {tool_name}…"


async def send_safe_reply(
    update: Update,
    text: Optional[str],
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    disable_preview: bool = False,
) -> None:
    """Envía un texto dividiéndolo en fragmentos si excede 4000 caracteres con formateo HTML nativo y fallback seguro.

    `disable_preview` desactiva la vista previa de enlaces: Telegram no visita ninguna URL del
    texto (lo usa la receta de documentos, cuyo contenido sale de un fichero no confiable).
    """
    msg = update.effective_message
    if not msg or not hasattr(msg, "reply_text") or not text:
        return

    # B4: Dividir en Markdown respetando párrafos antes de convertir a HTML para evitar etiquetas partidas
    raw_chunks = split_long_message(text, max_length=3500)
    if not raw_chunks:
        return

    last_idx = len(raw_chunks) - 1
    for idx, raw_chunk in enumerate(raw_chunks):
        chunk = markdown_to_telegram_html(raw_chunk)
        extra: Dict[str, Any] = (
            {"reply_markup": reply_markup} if (reply_markup is not None and idx == last_idx) else {}
        )
        if disable_preview:
            extra["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
        try:
            await msg.reply_text(chunk, parse_mode=ParseMode.HTML, **extra)
        except BadRequest as e:
            logger.warning(
                "Error al enviar con ParseMode.HTML (%s). Fallback a texto limpio.",
                type(e).__name__,
            )
            try:
                clean_text = strip_html_tags(chunk)
                await msg.reply_text(clean_text, parse_mode=None, **extra)
            except Exception as ex:
                logger.error("Error crítico enviando mensaje (%s).", type(ex).__name__)


@asynccontextmanager
async def keep_typing(
    bot: Any, chat_id: int, action: str = ChatAction.TYPING, interval: float = 4.0
) -> AsyncIterator[None]:
    """Mantiene visible la acción de chat (la de Telegram caduca a los ~5 s) mientras dura el bloque."""

    async def _loop() -> None:
        while True:
            with suppress(Exception):
                await bot.send_chat_action(chat_id=chat_id, action=action)
            await asyncio.sleep(interval)

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class ProgressReporter:
    """Mensaje de estado editado en vivo con las herramientas que Alfred va usando."""

    def __init__(self, message: Optional[Message]) -> None:
        self.message = message
        self.status: Optional[Message] = None
        self.lines: List[str] = []

    async def __call__(self, tool_name: str) -> None:
        label = progress_label(tool_name)
        if self.message is None or (self.lines and self.lines[-1] == label):
            return
        self.lines.append(label)
        text = "\n".join(self.lines[-4:])
        with suppress(Exception):
            if self.status is None:
                self.status = await self.message.reply_text(text)
            else:
                await self.status.edit_text(text)

    async def clear(self) -> None:
        if self.status is not None:
            with suppress(Exception):
                await self.status.delete()
            self.status = None


async def _react(message: Optional[Message], emoji: str) -> bool:
    """Reacciona a un mensaje con un emoji. Devuelve False si Telegram lo rechaza."""
    if message is None:
        return False
    try:
        await message.set_reaction(emoji)
        return True
    except Exception as e:
        logger.debug("No se pudo reaccionar al mensaje (%s).", type(e).__name__)
        return False


def _wake_if_sleeping(context: ContextTypes.DEFAULT_TYPE, source: str) -> None:
    if context.bot_data.get("is_sleeping", False):
        context.bot_data["is_sleeping"] = False
        logger.info("Wake-on-%s: Alfred se despierta ante un mensaje del usuario.", source)


def _memory_footer(result: ProcessResult) -> str:
    lines: List[str] = []
    for call in result.executed_calls:
        if call.name in ("memory_add", "memory_replace"):
            note = str(call.arguments.get("text") or call.arguments.get("new_text") or "").strip()
            if note:
                lines.append(f"📌 _Anotado: {note[:120]}_")
        elif call.name == "memory_remove":
            removed = str(call.arguments.get("text") or "").strip()
            if removed:
                lines.append(f"📌 _Eliminado de memoria: {removed[:120]}_")
    if not lines:
        return ""
    return "\n\n" + "\n".join(lines)


async def _deliver_result(
    update: Update, result: ProcessResult, tz: Optional[ZoneInfo] = None
) -> None:
    """Envía la respuesta del orquestador y, si procede, confirmación o botón «Deshacer memoria»."""
    footer = _memory_footer(result)
    if result.requires_approval:
        await dispatch_approval_request(
            update, result.pending_action, intro=(result.text or "") + footer, tz=tz
        )
    else:
        markup = (
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "↩️ Deshacer cambio en memoria",
                            callback_data=f"{MEM_UNDO_PREFIX}{result.memory_undo_id}",
                        )
                    ]
                ]
            )
            if result.memory_undo_id
            else None
        )
        await send_safe_reply(update, (result.text or "Entendido.") + footer, reply_markup=markup)


def _user_tz(context: ContextTypes.DEFAULT_TYPE) -> ZoneInfo:
    return ZoneInfo(context.bot_data.get("timezone", "Europe/Madrid"))


def _safe_redact(text: str, orchestrator: Any) -> str:
    """Enmascara datos sensibles si el orquestador está disponible y devuelve texto real."""
    if orchestrator and hasattr(orchestrator, "redact"):
        redacted = orchestrator.redact(text)
        if isinstance(redacted, str):
            return redacted
    return text


def _has_reply_context(msg: Optional[Message]) -> bool:
    """Comprueba si el mensaje de Telegram responde a otro mensaje con texto, cita o adjunto."""
    if msg is None:
        return False
    raw_quote = getattr(getattr(msg, "quote", None), "text", None)
    if isinstance(raw_quote, str) and raw_quote.strip():
        return True
    replied = getattr(msg, "reply_to_message", None)
    if replied is None:
        return False
    for attr in ("text", "caption"):
        val = getattr(replied, attr, None)
        if isinstance(val, str) and val.strip():
            return True
    replied_photo = getattr(replied, "photo", None)
    if isinstance(replied_photo, (list, tuple)) and len(replied_photo) > 0:
        return True
    doc_name = getattr(getattr(replied, "document", None), "file_name", None)
    if isinstance(doc_name, str) and doc_name.strip():
        return True
    for attr in ("voice", "audio"):
        if isinstance(getattr(getattr(replied, attr, None), "file_id", None), str):
            return True
    return False


async def _extract_reply_context(
    msg: Optional[Message],
    tz: ZoneInfo,
    orchestrator: Any = None,
    *,
    download_media: bool = True,
) -> Tuple[str, List[Attachment]]:
    """Recupera el texto, cita parcial y/o foto del mensaje de Telegram al que responde el usuario."""
    if msg is None:
        return "", []

    replied = getattr(msg, "reply_to_message", None)
    raw_quote = getattr(getattr(msg, "quote", None), "text", None)
    quote_text = raw_quote.strip() if isinstance(raw_quote, str) and raw_quote.strip() else ""

    body = ""
    media_tag = ""
    extra_attachments: List[Attachment] = []
    header = "[↩️ En respuesta a un mensaje citado]"

    if replied is not None:
        raw_text = getattr(replied, "text", None)
        raw_caption = getattr(replied, "caption", None)
        if isinstance(raw_text, str) and raw_text.strip():
            body = raw_text.strip()
        elif isinstance(raw_caption, str) and raw_caption.strip():
            body = raw_caption.strip()

        replied_photo = getattr(replied, "photo", None)
        if isinstance(replied_photo, (list, tuple)) and len(replied_photo) > 0:
            media_tag = "[📷 Imagen adjunta en el mensaje citado]"
            if download_media:
                try:
                    telegram_file = await replied_photo[-1].get_file()
                    data = bytes(await telegram_file.download_as_bytearray())
                    extra_attachments.append(Attachment(mime_type="image/jpeg", data=data))
                except Exception as exc:
                    logger.warning(
                        "No se pudo descargar la foto del mensaje citado (%s).",
                        type(exc).__name__,
                    )
        else:
            doc_name = getattr(getattr(replied, "document", None), "file_name", None)
            if isinstance(doc_name, str) and doc_name.strip():
                media_tag = f"[📄 Documento citado: {doc_name.strip()}]"
            elif isinstance(
                getattr(getattr(replied, "voice", None), "file_id", None), str
            ) or isinstance(getattr(getattr(replied, "audio", None), "file_id", None), str):
                media_tag = "[🎤 Nota de voz citada]"

        from_user = getattr(replied, "from_user", None)
        is_bot = getattr(from_user, "is_bot", None)
        author = "Alfred" if is_bot is True else ("Usuario" if is_bot is False else None)

        raw_date = getattr(replied, "date", None)
        when_str = ""
        if isinstance(raw_date, datetime):
            local_dt = (
                raw_date if raw_date.tzinfo else raw_date.replace(tzinfo=timezone.utc)
            ).astimezone(tz)
            when_str = f" ({local_dt:%Y-%m-%d %H:%M})"

        if author:
            header = f"[↩️ En respuesta al mensaje de {author}{when_str}]"
        elif when_str:
            header = f"[↩️ En respuesta a un mensaje citado{when_str}]"

    if not body and not quote_text and not media_tag:
        return "", []

    body_clean = (
        _truncate_output(_safe_redact(body, orchestrator), MAX_REPLY_CONTEXT_CHARS) if body else ""
    )
    quote_clean = (
        _truncate_output(_safe_redact(quote_text, orchestrator), MAX_REPLY_CONTEXT_CHARS)
        if quote_text
        else ""
    )

    parts: List[str] = []
    if media_tag:
        parts.append(media_tag)
    if quote_clean and body_clean and quote_clean != body_clean:
        parts.append(f"Fragmento citado: «{quote_clean}»\n\nMensaje completo:\n{body_clean}")
    elif quote_clean:
        parts.append(quote_clean)
    elif body_clean:
        parts.append(body_clean)

    prefix = f"{header}\n" + "\n".join(parts) + "\n[/↩️]"
    return prefix, extra_attachments


async def _run_agent_turn(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    attachments: Optional[List[Attachment]] = None,
) -> None:
    """Turno conversacional común a texto, voz, fotos, documentos y enlaces."""
    msg = update.effective_message
    if not msg or not update.effective_chat or not update.effective_user:
        return

    orchestrator = context.bot_data.get("orchestrator")
    if not orchestrator:
        await msg.reply_text(
            "⚠️ El orquestador de IA no está inicializado. Verifica la configuración de tu LLM."
        )
        return

    tz = _user_tz(context)
    reply_prefix, reply_attachments = await _extract_reply_context(
        msg, tz, orchestrator=orchestrator
    )
    enriched_text = f"{reply_prefix}\n\n{text}" if reply_prefix else text
    merged_attachments: Optional[List[Attachment]] = (
        [*reply_attachments, *(attachments or [])] if (reply_attachments or attachments) else None
    )

    await _react(msg, "👀")
    progress = ProgressReporter(msg)
    try:
        async with keep_typing(context.bot, update.effective_chat.id):
            result = await orchestrator.process_user_message(
                text=enriched_text,
                session_id=str(update.effective_user.id),
                tone=context.bot_data.get("alfred_tone"),
                attachments=merged_attachments,
                progress=progress,
            )
        await progress.clear()
        await _deliver_result(update, result, tz=tz)
    except Exception as e:
        await progress.clear()
        friendly = describe_llm_error(e, tz)
        if friendly:
            logger.error("Error del LLM al procesar mensaje (%s).", type(e).__name__)
            await msg.reply_text(friendly)
            return
        logger.error(
            "Error al procesar mensaje con el orquestador (%s).", type(e).__name__, exc_info=True
        )
        await msg.reply_text(f"⚠️ Ocurrió un error al procesar su solicitud: {e}")


async def dispatch_approval_request(
    update: Update, action, intro: str = "", tz: Optional[ZoneInfo] = None
) -> None:
    """Genera el mensaje interactivo con inline keyboard para solicitar confirmación.

    `intro` es el texto con el que el modelo anuncia la acción ("Eliminaré estos eventos:").
    Va en el mismo mensaje que la tarjeta: enviado aparte parece una respuesta cortada.
    """
    msg = update.effective_message
    if not msg or not hasattr(msg, "reply_text"):
        return

    intro = intro.strip()
    if len(intro) > MAX_APPROVAL_INTRO_CHARS:
        await send_safe_reply(update, intro)
        intro = ""

    call = action.tool_call
    effect = describe_supervised_action(call, tz or ZoneInfo("Europe/Madrid"))
    effect_line = f"• <b>Efecto:</b> {escape_html(effect)}\n" if effect else ""
    args_str = json.dumps(call.arguments, indent=2, ensure_ascii=False)
    if len(args_str) > 1200:
        args_str = args_str[:1200] + "\n  ... (truncado)"
    args_str = escape_html(args_str)

    if action.permission == PermissionLevel.CONFIRM_DESTRUCTIVE:
        prompt_text = (
            "🚨 <b>ATENCIÓN: SOLICITUD DE ACCIÓN DESTRUCTIVA</b>\n\n"
            f"{effect_line}"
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
            f"{effect_line}"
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

    markup = InlineKeyboardMarkup(keyboard)
    if intro:
        try:
            await msg.reply_text(
                f"{markdown_to_telegram_html(intro)}\n\n{prompt_text}",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return
        except BadRequest as e:
            logger.warning(
                "Introducción de la confirmación no válida en HTML (%s).", type(e).__name__
            )
            await send_safe_reply(update, intro)
    await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _safe_edit_html(
    query: Any, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    """Edita un mensaje HTML ignorando 'Message is not modified' (p. ej. al pulsar Actualizar)."""
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
