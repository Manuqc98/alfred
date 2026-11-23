"""Handlers de comandos, mensajes y callbacks para el Gateway de Telegram."""

import asyncio
import gc
import json
import logging
import os
import re
import signal
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import psutil
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Conflict, NetworkError
from telegram.ext import ContextTypes

from alfred.agent.loop import ProcessResult, _truncate_output
from alfred.agent.prompt import TONOS_DISPONIBLES
from alfred.finance.update import update_wealth
from alfred.gateway.formatting import (
    escape_html,
    markdown_to_telegram_html,
    split_long_message,
    strip_html_tags,
)
from alfred.gateway.termo import (
    TERMO_ASK_PREFIX,
    TERMO_CMD_PREFIX,
    TERMO_OFF_OK_PREFIX,
    build_termo_keyboard,
    build_termo_off_confirm_keyboard,
    end_of_today,
    format_termo_status,
    parse_termo_args,
    parse_termo_json,
)
from alfred.gym.planner import REDO_PREFIX
from alfred.health.store import HEALTH_STATE_KEY
from alfred.llm.errors import describe_llm_error
from alfred.llm.types import Attachment, ToolCall
from alfred.mcp.client import OBSIDIAN_SERVER
from alfred.memory.db import clear_history, get_state, set_state
from alfred.memory.longterm import MEMORY_FILES
from alfred.security.actions import describe_supervised_action, format_approved_result
from alfred.security.permissions import PermissionLevel
from alfred.system.obsidian import is_obsidian_running, start_obsidian
from alfred.tools.gym import start_planning

logger = logging.getLogger("alfred.gateway.handlers")
START_TIME = time.time()

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # Límite de descarga de la Bot API
PLAIN_TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml"}
# Documentos con esta etiqueta en el pie van a la carpeta de extractos, sin LLM
EXTRACT_TAG = "#extracto"
FIN_UPDATE_CALLBACK = "fin_update"
MEM_UNDO_PREFIX = "mem_undo:"
# Más largo que esto, el texto previo a una confirmación se envía aparte (límite de 4096)
MAX_APPROVAL_INTRO_CHARS = 2000
MAX_REPLY_CONTEXT_CHARS = 4000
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
    ("finance_", "📈 Consultando finanzas…"),
    ("broker", "📈 Consultando finanzas…"),
    ("openbanking", "📈 Consultando finanzas…"),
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
) -> None:
    """Envía un texto dividiéndolo en fragmentos si excede 4000 caracteres con formateo HTML nativo y fallback seguro."""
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
        try:
            await msg.reply_text(chunk, parse_mode=ParseMode.HTML, **extra)
        except BadRequest as e:
            logger.warning("Error al enviar con ParseMode.HTML (%s). Fallback a texto limpio.", e)
            try:
                clean_text = strip_html_tags(chunk)
                await msg.reply_text(clean_text, parse_mode=None, **extra)
            except Exception as ex:
                logger.error("Error crítico enviando mensaje: %s", ex)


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
        logger.debug("No se pudo reaccionar al mensaje: %s", e)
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
                    logger.warning("No se pudo descargar la foto del mensaje citado: %s", exc)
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
            logger.error("Error del LLM al procesar mensaje: %s", e)
            await msg.reply_text(friendly)
            return
        logger.error("Error al procesar mensaje con el orquestador: %s", e, exc_info=True)
        await msg.reply_text(f"⚠️ Ocurrió un error al procesar su solicitud: {e}")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Alfred</b> a su servicio.\n\n"
        "Asistente personal proactivo activo en su equipo local.\n\n"
        "<b>Qué puede enviarme:</b>\n"
        "• Texto o notas de voz en lenguaje natural\n"
        "• <code>+idea rápida</code> — se guarda al instante en el inbox del vault (#idea, #gasto…)\n"
        "• Un enlace — lo resumo y lo guardo para leer después\n"
        "• Fotos (tickets, carteles, pizarras) y documentos PDF/Office\n"
        "• Extractos de banco o bróker con <code>#extracto</code> en el pie — se guardan en el vault\n"
        "• «Recuérdame mañana a las 9…» o «cada lunes revisa…»\n\n"
        "<b>Comandos:</b>\n"
        "• /briefing — Morning Briefing bajo demanda\n"
        "• /pensar — Pensarlo a fondo con Gemini 4 Argon (tarda un par de minutos)\n"
        "• /rutinas — Planificar la semana de gimnasio en Hevy y Calendar\n"
        "• /termo — Estado y control directo del termo (sin IA)\n"
        "• /consumo — Gasto estimado de Gemini este mes\n"
        "• /reminders — Recordatorios y tareas programadas\n"
        "• /nota — Captura rápida en el vault\n"
        "• /leer — Enlaces pendientes de leer\n"
        "• /tone — Consultar o cambiar el tono (jarvis, cercano, ejecutivo, mentor)\n"
        "• /status — Diagnóstico del daemon, recursos y próximas tareas\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /clear — Archivar la conversación (guardando antes lo importante en memoria)\n"
        "• /sleep · /wake — Hibernación y despertar\n"
        "• /shutdown — Apagar completamente el proceso en el PC"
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
    """Comando /status: Diagnóstico de recursos, uptime, MCP, Obsidian y próximas tareas."""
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
    obsidian_online = is_obsidian_running(
        context.bot_data.get("obsidian_host", "127.0.0.1"),
        context.bot_data.get("obsidian_port", 27124),
    )
    obsidian_status = (
        "🟢 En ejecución (REST API lista)"
        if obsidian_online
        else "🟡 Cerrado / Inactivo (vault directo OK)"
    )

    # MCP + herramientas internas
    mcp_mgr = context.bot_data.get("mcp_manager")
    tool_count = len(mcp_mgr.get_tools()) if mcp_mgr else 0
    orchestrator = context.bot_data.get("orchestrator")
    local_count = len(orchestrator.local_tools.get_tools()) if orchestrator else 0

    llm_info = context.bot_data.get("llm_model", "gemini-3.5-flash-lite")
    is_sleeping = context.bot_data.get("is_sleeping", False)
    mode_str = "🌙 Hibernando (Standby)" if is_sleeping else "☀️ Activo y a la escucha"

    engine = context.bot_data.get("proactivity_engine")
    next_task_str = "Ninguna programada"
    if engine and hasattr(engine, "upcoming"):
        upcoming = engine.upcoming(limit=1)
        if upcoming:
            title, when = upcoming[0]
            next_task_str = f"{escape_html(title)} — {when.strftime('%d/%m/%Y %H:%M')}"

    # Incidencias del PC que el vigilante ya ha avisado y siguen sin resolver
    pc_line = ""
    incidents = await engine.pc_incidents() if engine and hasattr(engine, "pc_incidents") else None
    if incidents is not None:
        pc_status = "⚠️ " + escape_html("; ".join(incidents)) if incidents else "✅ Sin incidencias"
        pc_line = f"\n• <b>PC:</b> {pc_status}"

    # Datos del reloj: solo con el receptor de salud activo
    health_line = ""
    if context.bot_data.get("health_receiver") and context.bot_data.get("db_path"):
        received_at = await get_state(context.bot_data["db_path"], HEALTH_STATE_KEY)
        health_line = f"\n• <b>Salud:</b> {describe_health_age(received_at)}"

    status_text = (
        "📊 <b>Estado del Sistema — Alfred</b>\n\n"
        f"• <b>Modo operativo:</b> <code>{mode_str}</code>\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Modelo LLM:</b> <code>{llm_info}</code>\n"
        f"• <b>Herramientas:</b> <code>{tool_count} MCP + {local_count} internas</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{alfred_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro)\n"
        f"• <b>Próxima tarea:</b> <code>{next_task_str}</code>"
        f"{pc_line}"
        f"{health_line}"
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

    engine = context.bot_data.get("proactivity_engine")
    if not context.bot_data.get("orchestrator") or not engine:
        await msg.reply_text("❌ El orquestador LLM no está activo actualmente.")
        return

    status_msg = await msg.reply_text(
        "⏳ <i>Consultando agenda, tareas y notas para su Morning Briefing...</i>",
        parse_mode=ParseMode.HTML,
    )

    session_id = str(update.effective_user.id) if update.effective_user else None
    try:
        text = await engine.generate_morning_briefing(session_id)
        with suppress(Exception):
            await status_msg.delete()
        await send_safe_reply(update, text or "No he encontrado nada relevante para hoy.")
    except Exception as exc:
        logger.error("Error al generar briefing bajo demanda: %s", exc)
        await status_msg.edit_text(
            describe_llm_error(exc, _user_tz(context)) or f"❌ Error al generar el briefing: {exc}",
            parse_mode=None,
        )


async def think_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /pensar <pregunta>: respuesta a fondo con Gemini 4 Argon (Antigravity) o la API."""
    msg = update.effective_message
    if not msg:
        return
    thinker = context.bot_data.get("deep_thinker")
    question = " ".join(context.args or []).strip()
    if not thinker:
        await msg.reply_text("❌ El modo /pensar no está activo.")
        return
    reply_prefix, _ = await _extract_reply_context(
        msg,
        _user_tz(context),
        orchestrator=context.bot_data.get("orchestrator"),
        download_media=False,
    )
    if reply_prefix:
        question = (
            f"{reply_prefix}\n\n{question}"
            if question
            else f"{reply_prefix}\n\nAnaliza en detalle este mensaje."
        )
    if not question:
        await msg.reply_text(
            "🧠 Uso: <code>/pensar pregunta</code>\n"
            "Reúno los datos que hagan falta y Gemini 4 Argon lo piensa a fondo con tu contexto. "
            "Tarda uno o dos minutos.",
            parse_mode=ParseMode.HTML,
        )
        return
    if thinker.busy:
        await msg.reply_text("⏳ Ya estoy pensando otra pregunta; te aviso al terminar.")
        return

    status = await msg.reply_text(
        f"🧠 <i>Pensando a fondo con {escape_html(thinker.model_label)}… "
        "Puedes seguir escribiéndome mientras tanto.</i>",
        parse_mode=ParseMode.HTML,
    )
    # En segundo plano: las actualizaciones de Telegram son secuenciales y esto tarda minutos
    context.application.create_task(
        _deep_think_reply(update, context, thinker, question, status), update=update
    )


async def _deep_think_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    thinker: Any,
    question: str,
    status: Message,
) -> None:
    session_id = str(update.effective_user.id) if update.effective_user else "default"
    try:
        result = await thinker.think(question, session_id, tone=context.bot_data.get("alfred_tone"))
    except Exception as exc:
        logger.error("Error en /pensar: %s", exc)
        with suppress(Exception):
            await status.edit_text(
                describe_llm_error(exc, _user_tz(context)) or f"❌ No he podido pensarlo: {exc}"
            )
        return
    with suppress(Exception):
        await status.delete()
    footer = (
        f"🧠 {result.model} vía Antigravity · {result.seconds:.0f} s"
        if result.source == "antigravity"
        else f"⚠️ Antigravity no disponible: respondido con la API ({result.model})"
    )
    await send_safe_reply(update, f"{result.text}\n\n_{footer}_")


async def routines_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /rutinas [actual] [indicaciones]: planifica la semana de gimnasio (ADR-022)."""
    msg = update.effective_message
    if not msg:
        return
    args = list(context.args or [])
    semana = args.pop(0) if args and args[0].lower() in ("actual", "esta") else ""
    started = start_planning(context.application, semana, " ".join(args))
    await msg.reply_text(f"🏋️ {escape_html(started)}", parse_mode=ParseMode.HTML)


async def _handle_gym_redo(query, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botón «Rehacer» del plan de gimnasio: vuelve a planificar esa misma semana."""
    planner = context.bot_data.get("gym_planner")
    chat_id = context.bot_data.get("allowed_user_id")
    try:
        monday = date.fromisoformat(data.split(":", 1)[1])
    except ValueError:
        return
    original = query.message.text_html if query.message and query.message.text else ""
    # La consulta ya está respondida (callback_query_handler): el aviso va en el propio mensaje
    if not planner or not chat_id or planner.busy:
        note = (
            "⏳ <i>Ya estoy planificando una semana: llegará en un mensaje aparte.</i>"
            if planner and planner.busy
            else "⚠️ <i>El planificador de gimnasio no está activo.</i>"
        )
        with suppress(Exception):
            await query.edit_message_text(f"{original}\n\n{note}", parse_mode=ParseMode.HTML)
        return
    with suppress(Exception):
        await query.edit_message_text(
            f"{original}\n\n🔁 <i>Rehaciendo la semana…</i>", parse_mode=ParseMode.HTML
        )
    context.application.create_task(planner.run_and_deliver(context.bot, int(chat_id), monday))


async def _fetch_termo_card(
    mcp_manager: Any, tz: ZoneInfo, now: Optional[datetime] = None
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Consulta `termo_estado` + `termo_plan` por MCP y devuelve tarjeta HTML + teclado rápido."""
    try:
        raw_status = await mcp_manager.call_tool("termo_estado", {})
    except Exception as exc:
        logger.warning("Error leyendo termo_estado en /termo: %s", exc)
        return f"❌ No pude consultar el termo: <code>{escape_html(str(exc)[:200])}</code>", None

    status = parse_termo_json(raw_status)
    if not status or "error" in status:
        detail = (
            str(status.get("error"))
            if isinstance(status, dict) and status.get("error")
            else (raw_status or "sin respuesta")[:200]
        )
        return f"❌ No pude leer el estado del termo: <code>{escape_html(detail)}</code>", None

    plan: Optional[Dict[str, Any]] = None
    try:
        plan = parse_termo_json(await mcp_manager.call_tool("termo_plan", {"dias": 1}))
    except Exception as exc:
        logger.debug("No se pudo leer termo_plan en /termo: %s", exc)

    local_now = (now or datetime.now(tz)).astimezone(tz)
    return (
        format_termo_status(status, plan, tz, now=local_now),
        build_termo_keyboard(local_now, tz),
    )


async def _apply_termo_mode(
    mcp_manager: Any,
    orchestrator: Any,
    session_id: Optional[str],
    tool_args: Dict[str, Any],
    args_summary: str,
    tz: ZoneInfo,
) -> Tuple[bool, str]:
    """Ejecuta `termo_modo` directamente sin pasar por el LLM y devuelve `(ok, html)`."""
    try:
        raw = await mcp_manager.call_tool("termo_modo", tool_args)
    except Exception as exc:
        logger.warning("Error ejecutando termo_modo en /termo: %s", exc)
        return (
            False,
            f"❌ No pude cambiar el modo del termo: <code>{escape_html(str(exc)[:200])}</code>",
        )

    data = parse_termo_json(raw)
    if isinstance(data, dict) and "error" in data:
        return (
            False,
            f"❌ El termo rechazó el cambio: <code>{escape_html(str(data['error'])[:240])}</code>",
        )

    call = ToolCall(id="termo_cmd", name="termo_modo", arguments=dict(tool_args))
    direct = format_approved_result(call, raw, False, tz)
    if direct is None:
        return (
            False,
            f"⚠️ Respuesta inesperada del termo: <code>{escape_html((raw or '')[:200])}</code>",
        )

    if orchestrator and session_id:
        with suppress(Exception):
            await orchestrator.record_exchange(session_id, f"/termo {args_summary}".strip(), direct)
    return True, markdown_to_telegram_html(direct)


async def termo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /termo [estado|auto|boost [min|Xh]|off <hoy|Xh|Xd|ISO>] sin pasar por el LLM."""
    msg = update.effective_message
    if not msg:
        return
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await msg.reply_text("❌ Las herramientas del termo (wiz-termo-pvpc) no están disponibles.")
        return

    tz = _user_tz(context)
    now = datetime.now(tz)
    args = list(context.args or [])
    tool_args, err_html, needs_confirm = parse_termo_args(args, now, tz)

    if err_html is not None:
        await msg.reply_text(err_html, parse_mode=ParseMode.HTML)
        return

    if tool_args is None:
        card_html, kb = await _fetch_termo_card(mcp_manager, tz, now)
        await msg.reply_text(card_html, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if needs_confirm:
        hasta_iso = str(tool_args["hasta"])
        effect = (
            describe_supervised_action(
                ToolCall(id="termo_cmd", name="termo_modo", arguments=tool_args), tz
            )
            or f"⛔ Desactiva el termo hasta <code>{escape_html(hasta_iso)}</code>."
        )
        await msg.reply_text(
            "⚠️ <b>Confirmación de apagado del termo</b>\n\n"
            f"{escape_html(effect)}\n\n"
            "¿Confirmas desactivar el termo hasta entonces?",
            parse_mode=ParseMode.HTML,
            reply_markup=build_termo_off_confirm_keyboard(hasta_iso),
        )
        return

    orchestrator = context.bot_data.get("orchestrator")
    session_id = str(update.effective_user.id) if update.effective_user else None
    ok, confirm_html = await _apply_termo_mode(
        mcp_manager, orchestrator, session_id, tool_args, " ".join(args), tz
    )
    if not ok:
        await msg.reply_text(confirm_html, parse_mode=ParseMode.HTML)
        return
    card_html, kb = await _fetch_termo_card(mcp_manager, tz, datetime.now(tz))
    body = f"{confirm_html}\n\n{card_html}" if kb is not None else confirm_html
    await msg.reply_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _safe_edit_html(
    query: Any, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    """Edita un mensaje HTML ignorando 'Message is not modified' (p. ej. al pulsar Actualizar)."""
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def _handle_termo_callback(query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botones inline de `/termo`: auto, boost, off con confirmación explícita y actualizar."""
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await _safe_edit_html(
            query, "❌ Las herramientas del termo (wiz-termo-pvpc) no están disponibles."
        )
        return

    tz = _user_tz(context)
    now = datetime.now(tz)
    orchestrator = context.bot_data.get("orchestrator")
    session_id = str(query.from_user.id) if getattr(query, "from_user", None) else None

    if data == f"{TERMO_CMD_PREFIX}refresh":
        card_html, kb = await _fetch_termo_card(mcp_manager, tz, now)
        await _safe_edit_html(query, card_html, reply_markup=kb)
        return

    if data.startswith(TERMO_ASK_PREFIX):
        choice = data[len(TERMO_ASK_PREFIX) :]
        if choice == "off_today":
            hasta = end_of_today(now, tz)
        elif choice == "off_24h":
            hasta = now + timedelta(hours=24)
        else:
            return
        hasta_iso = hasta.isoformat(timespec="minutes")
        effect = (
            describe_supervised_action(
                ToolCall(
                    id="termo_cb",
                    name="termo_modo",
                    arguments={"modo": "off", "hasta": hasta_iso},
                ),
                tz,
            )
            or f"⛔ Desactiva el termo hasta el {hasta:%d/%m %H:%M}."
        )
        await _safe_edit_html(
            query,
            "⚠️ <b>Confirmación de apagado del termo</b>\n\n"
            f"{escape_html(effect)}\n\n"
            "¿Confirmas desactivar el termo hasta entonces?",
            reply_markup=build_termo_off_confirm_keyboard(hasta_iso),
        )
        return

    tool_args: Optional[Dict[str, Any]] = None
    summary = ""
    if data == f"{TERMO_CMD_PREFIX}auto":
        tool_args = {"modo": "auto"}
        summary = "auto"
    elif data.startswith(f"{TERMO_CMD_PREFIX}boost:"):
        try:
            minutes = int(data.split(":", 2)[2])
        except ValueError:
            return
        if not 15 <= minutes <= 360:
            return
        tool_args = {"modo": "boost", "minutos": minutes}
        summary = f"boost {minutes}m"
    elif data.startswith(TERMO_OFF_OK_PREFIX):
        hasta_iso = data[len(TERMO_OFF_OK_PREFIX) :].strip()
        try:
            datetime.fromisoformat(hasta_iso)
        except ValueError:
            return
        tool_args = {"modo": "off", "hasta": hasta_iso}
        summary = f"off {hasta_iso}"

    if tool_args is None:
        return

    _, confirm_html = await _apply_termo_mode(
        mcp_manager, orchestrator, session_id, tool_args, summary, tz
    )
    card_html, kb = await _fetch_termo_card(mcp_manager, tz, datetime.now(tz))
    body = f"{confirm_html}\n\n{card_html}" if kb is not None else confirm_html
    await _safe_edit_html(query, body, reply_markup=kb)


async def _handle_memory_undo(query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botón «↩️ Deshacer cambio en memoria»: restaura el estado previo de USER/MEMORY.md."""
    snap_id = data[len(MEM_UNDO_PREFIX) :]
    orchestrator = context.bot_data.get("orchestrator")
    original = query.message.text_html if query.message and query.message.text else ""
    ltm = getattr(orchestrator, "long_term_memory", None)
    undo_registry = getattr(orchestrator, "memory_undo_registry", None)
    snap = undo_registry.pop(snap_id) if undo_registry else None

    if not snap or not ltm:
        note = "⚠️ <i>Este cambio en memoria ya expiró o ya fue deshecho.</i>"
        body = f"{original}\n\n{note}" if original else note
        await _safe_edit_html(query, body, reply_markup=None)
        return

    for file_key, prev_content in snap.files.items():
        ltm.restore(file_key, prev_content)

    names = ", ".join(MEMORY_FILES.get(k, f"{k}.md") for k in snap.files)
    logger.info("Cambio en memoria deshecho por el usuario (%s).", names)
    note = f"↩️ <i>Cambio en memoria deshecho ({escape_html(names)} restaurado).</i>"
    body = f"{original}\n\n{note}" if original else note
    await _safe_edit_html(query, body, reply_markup=None)


async def usage_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /consumo: gasto estimado de la API del LLM en el mes en curso."""
    msg = update.effective_message
    if not msg:
        return
    budget = getattr(context.bot_data.get("orchestrator"), "budget", None)
    if not budget:
        await msg.reply_text("❌ El contador de consumo no está activo.")
        return
    await msg.reply_text(await budget.usage_report(), parse_mode=ParseMode.HTML)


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
        "• Rutinas automáticas (briefings, heartbeat) en pausa; sus recordatorios siguen activos.\n"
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


# Código de salida de /shutdown: la unidad systemd lo declara en RestartPreventExitStatus
SHUTDOWN_EXIT_CODE = 3
SHUTDOWN_REQUESTED = "shutdown_requested"


def shutdown_exit_code(bot_data: Dict[str, Any]) -> Optional[int]:
    """El código con el que debe salir el proceso si el usuario pidió /shutdown."""
    return SHUTDOWN_EXIT_CODE if bot_data.get(SHUTDOWN_REQUESTED) else None


async def _graceful_exit(application: Any) -> None:
    await asyncio.sleep(1.0)
    logger.info("Apagado ordenado solicitado por el usuario desde Telegram.")
    application.stop_running()
    os.kill(os.getpid(), signal.SIGINT)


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
    """Comando /clear: Consolida lo importante en memoria y archiva el contexto de la sesión."""
    if not update.message or not update.effective_user:
        return

    db_path: Path = context.bot_data.get("db_path", Path("alfred.db"))
    session_id = str(update.effective_user.id)

    memory_note = ""
    orchestrator = context.bot_data.get("orchestrator")
    if orchestrator:
        try:
            summary = await orchestrator.consolidate_session(session_id)
            if summary:
                memory_note = f"\n🧠 <i>Memoria: {escape_html(summary)}</i>"
        except Exception as e:
            logger.warning("No se pudo consolidar la memoria antes de /clear: %s", e)

    archived_count = await clear_history(db_path, session_id=session_id)
    await update.message.reply_text(
        f"🧹 <b>Contexto reiniciado con éxito.</b>\n"
        f"Se han archivado <code>{archived_count}</code> mensajes anteriores. Comenzamos una sesión limpia."
        f"{memory_note}",
        parse_mode=ParseMode.HTML,
    )


async def tone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /tone: Consulta o cambia (de forma persistente) el tono conversacional de Alfred."""
    if not update.message:
        return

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
    db_path = context.bot_data.get("db_path")
    if db_path:
        await set_state(db_path, "tone", nuevo_tono)
    await update.message.reply_text(
        f"🎭 <b>Tono actualizado:</b> <code>{nuevo_tono}</code>\n"
        f"<i>{TONOS_DISPONIBLES[nuevo_tono]}</i>",
        parse_mode=ParseMode.HTML,
    )


async def reminders_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /reminders: Lista las tareas programadas con botón para cancelarlas."""
    if not update.message:
        return

    engine = context.bot_data.get("proactivity_engine")
    if not engine:
        await update.message.reply_text("⚠️ El motor proactivo no está disponible.")
        return
    jobs = await engine.list_jobs()
    if not jobs:
        await update.message.reply_text(
            "⏰ No hay recordatorios ni tareas programadas.\n"
            "<i>Pídamelo en lenguaje natural: «recuérdame mañana a las 9 llamar al banco».</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = "\n".join(f"• {escape_html(engine.describe(j))}" for j in jobs)
    keyboard = [
        [InlineKeyboardButton(f"🗑 #{j.id} {j.title[:28]}", callback_data=f"job_cancel:{j.id}")]
        for j in jobs[:20]
    ]
    await update.message.reply_text(
        f"⏰ <b>Tareas programadas</b>\n\n{lines}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def _quick_capture(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Guarda `text` en el vault sin pasar por el LLM (append-only)."""
    msg = update.effective_message
    writer = context.bot_data.get("vault_writer")
    if not msg:
        return
    if not writer:
        await msg.reply_text("⚠️ La captura en el vault no está disponible.")
        return
    try:
        written = writer.append(text)
    except ValueError as e:
        await msg.reply_text(f"⚠️ No se pudo guardar: {e}")
        return

    routed = written != writer.inbox_path()
    if not await _react(msg, "✍") or routed:
        await msg.reply_text(
            f"✍️ Guardado en <code>{escape_html(written)}</code>", parse_mode=ParseMode.HTML
        )


async def nota_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /nota <texto>: Captura rápida en el vault."""
    if not update.message:
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await update.message.reply_text(
            "✍️ Uso: <code>/nota texto a guardar</code> (o escriba un mensaje que empiece por <code>+</code>).",
            parse_mode=ParseMode.HTML,
        )
        return
    await _quick_capture(update, context, text)


async def leer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /leer: Lista los enlaces pendientes de la nota de lectura."""
    if not update.message:
        return
    writer = context.bot_data.get("vault_writer")
    note = context.bot_data.get("read_later_note", "03_Resources/Leer_despues.md")
    items = writer.pending_items(note) if writer else []
    if not items:
        await update.message.reply_text("📚 No hay enlaces pendientes de leer.")
        return
    listing = "\n".join(f"• {item}" for item in items)
    await send_safe_reply(update, f"📚 **Pendientes de leer** ({len(items)})\n\n{listing}")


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
            logger.warning("Introducción de la confirmación no válida en HTML (%s).", e)
            await send_safe_reply(update, intro)
    await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=markup)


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
        logger.error("Error al procesar nota de voz: %s", e, exc_info=True)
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
        logger.error("Error descargando la foto: %s", e)
        await update.message.reply_text(f"⚠️ No pude descargar la imagen: {e}")
        return

    caption = (update.message.caption or "").strip()
    text = f"[📷 Imagen adjunta] {caption}" if caption else PHOTO_DEFAULT_PROMPT
    await _run_agent_turn(
        update, context, text, attachments=[Attachment(mime_type="image/jpeg", data=data)]
    )


async def _document_to_markdown(path: Path, mcp_manager: Any) -> Optional[str]:
    """Extrae el texto de un documento: lectura directa o conversión con markitdown (MCP)."""
    if path.suffix.lower() in PLAIN_TEXT_SUFFIXES:
        return path.read_text(encoding="utf-8", errors="ignore")
    if not mcp_manager:
        return None
    try:
        return await mcp_manager.call_tool("convert_to_markdown", {"uri": path.as_uri()})
    except Exception as e:
        logger.error("Error convirtiendo documento con markitdown: %s", e)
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
        logger.error("Error procesando documento: %s", e, exc_info=True)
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
        logger.error("Error guardando un extracto: %s", err)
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


async def _handle_finance_update(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await query.edit_message_text("❌ Las herramientas de finanzas no están disponibles.")
        return
    await query.edit_message_text(
        "⏳ <i>Importando extractos y sincronizando IBKR y bancos…</i>", parse_mode=ParseMode.HTML
    )
    if query.message:
        await query.message.reply_text(await update_wealth(mcp_manager), parse_mode=ParseMode.HTML)


async def _execute_approved(update: Update, context: ContextTypes.DEFAULT_TYPE, action) -> None:
    """Ejecuta una acción aprobada mostrando progreso y encadena nuevas confirmaciones."""
    orchestrator = context.bot_data["orchestrator"]
    progress = ProgressReporter(update.effective_message)
    chat_id = update.effective_chat.id if update.effective_chat else None
    try:
        if chat_id is not None:
            async with keep_typing(context.bot, chat_id):
                final_response = await orchestrator.execute_approved_action(
                    action, progress=progress
                )
        else:
            final_response = await orchestrator.execute_approved_action(action, progress=progress)
    finally:
        await progress.clear()
    await send_safe_reply(update, final_response)
    new_pending = orchestrator.action_registry.get_by_session(action.session_id)
    if new_pending:
        await dispatch_approval_request(update, new_pending, tz=_user_tz(context))


async def _handle_reminder_callback(query, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    engine = context.bot_data.get("proactivity_engine")
    original = query.message.text_html if query.message and query.message.text else ""
    if not engine:
        await query.edit_message_text("⚠️ El motor proactivo no está disponible.")
        return

    if data.startswith("rem_done:"):
        await query.edit_message_text(f"{original}\n\n✅ <i>Hecho</i>", parse_mode=ParseMode.HTML)
        return

    if data.startswith("due_done:"):
        found = await engine.mark_due_done(data.split(":", 1)[1])
        note = (
            "✅ <i>Hecho: no avisaré más de esta fecha</i>"
            if found
            else "⚠️ <i>Vencimiento no encontrado</i>"
        )
        await query.edit_message_text(f"{original}\n\n{note}", parse_mode=ParseMode.HTML)
        return

    if data.startswith("rem_snooze:"):
        _, snooze_id, minutes = data.split(":")
        new_job = await engine.snooze(int(snooze_id), int(minutes))
        if not new_job:
            await query.edit_message_text(
                f"{original}\n\n⚠️ <i>Recordatorio no encontrado</i>", parse_mode=ParseMode.HTML
            )
            return
        next_run = engine.get_next_run(f"job:{new_job.id}")
        when = next_run.strftime("%d/%m %H:%M") if next_run else "más tarde"
        await query.edit_message_text(
            f"{original}\n\n⏰ <i>Pospuesto hasta {when}</i>", parse_mode=ParseMode.HTML
        )
        return

    if data.startswith("job_cancel:"):
        job_id = int(data.split(":", 1)[1])
        cancelled = await engine.cancel_job(job_id)
        jobs = await engine.list_jobs()
        lines = "\n".join(f"• {escape_html(engine.describe(j))}" for j in jobs) or "(ninguna)"
        keyboard = [
            [InlineKeyboardButton(f"🗑 #{j.id} {j.title[:28]}", callback_data=f"job_cancel:{j.id}")]
            for j in jobs[:20]
        ]
        status = (
            f"🗑 Tarea #{job_id} cancelada." if cancelled else f"⚠️ No existe la tarea #{job_id}."
        )
        await query.edit_message_text(
            f"{status}\n\n⏰ <b>Tareas programadas</b>\n\n{lines}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
        )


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
        if not started:
            await query.edit_message_text(
                "❌ <b>No se pudo iniciar Obsidian automáticamente.</b>\nPuede abrirlo manualmente en su escritorio.",
                parse_mode=ParseMode.HTML,
            )
            return
        mcp_mgr = context.bot_data.get("mcp_manager")
        connected = await mcp_mgr.connect_server(OBSIDIAN_SERVER) if mcp_mgr else False
        detail = (
            "La API REST y las herramientas de Obsidian están operativas."
            if connected
            else "Obsidian está abierto, pero no se pudo conectar su servidor MCP (las herramientas vault_* siguen disponibles)."
        )
        await query.edit_message_text(
            f"🟢 <b>Obsidian iniciado correctamente.</b>\n{detail}",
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

        # Con su propio código de salida: systemd relanza a Alfred tras cualquier otro cierre
        # (earlyoom, un fallo), pero no tras este (ADR-026)
        context.application.bot_data[SHUTDOWN_REQUESTED] = True
        asyncio.create_task(_graceful_exit(context.application))
        return

    # 3. Patrimonio: importar los extractos recibidos con #extracto
    if data == FIN_UPDATE_CALLBACK:
        await _handle_finance_update(query, context)
        return

    # 3a. Rehacer la semana de gimnasio
    if data.startswith(REDO_PREFIX):
        await _handle_gym_redo(query, context, data)
        return

    # 3b. Recordatorios y tareas programadas
    if data.startswith(("rem_done:", "rem_snooze:", "job_cancel:", "due_done:")):
        await _handle_reminder_callback(query, context, data)
        return

    # 3c. Control directo del termo (/termo)
    if data.startswith((TERMO_CMD_PREFIX, TERMO_ASK_PREFIX, TERMO_OFF_OK_PREFIX)):
        await _handle_termo_callback(query, context, data)
        return

    # 3d. Deshacer cambio en memoria a largo plazo (USER.md / MEMORY.md)
    if data.startswith(MEM_UNDO_PREFIX):
        await _handle_memory_undo(query, context, data)
        return

    # 4. Acciones del Permission Gate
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
        await _execute_approved(update, context, action)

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
        await _execute_approved(update, context, action)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Último recurso para los errores que ningún handler capturó y para los del long polling.

    Los cortes de red se resuelven solos (el polling reintenta): una línea, sin traza. El resto
    se registra con traza y, si venía de un mensaje del usuario, se le avisa. El contenido del
    update nunca se registra.
    """
    error = context.error
    # BadRequest hereda de NetworkError, pero es un fallo de la petición, no de la red
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        logger.warning("Fallo de red con Telegram (%s): %s", type(error).__name__, error)
        return
    if isinstance(error, Conflict):
        logger.warning("Otro proceso está usando el token del bot (409 Conflict).")
        return

    logger.error("Error no capturado (%s).", type(error).__name__, exc_info=error)
    if not isinstance(update, Update) or not update.effective_chat or not update.effective_user:
        return
    if update.effective_user.id != context.bot_data.get("allowed_user_id"):
        return
    try:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="⚠️ Ha ocurrido un error interno al procesar su mensaje. Ha quedado registrado.",
        )
    except Exception as err:
        logger.warning("No se pudo avisar del error interno: %s", err)
