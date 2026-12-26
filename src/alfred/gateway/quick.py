"""Comandos de consulta sin LLM (0 tokens): /patrimonio, /gastos, /vencimientos, /mercados y /salud.

Cada uno lee su fuente en código (Folio, `VENCIMIENTOS.md`, Tradeando, stocks200WMA y los datos
del reloj), la formatea en HTML y responde. Ninguno escribe en el historial (`messages`): sus
cifras no deben llegar a Gemini en el turno siguiente.
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, List, Mapping, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from alfred.finance import stocks200wma
from alfred.finance.spending import monthly_spending_section
from alfred.finance.update import update_wealth
from alfred.gateway.formatting import escape_html, spanish_number
from alfred.gateway.media import FIN_SYNC_CALLBACK, FIN_UPDATE_CALLBACK
from alfred.gateway.turn import _user_tz, send_safe_reply
from alfred.health.summary import night_summary, week_summary
from alfred.proactivity.briefing_data import unwrap_external_content
from alfred.proactivity.due_dates import describe_due, parse_due_dates

logger = logging.getLogger("alfred.gateway.handlers.quick")

TRADEANDO_SERVER = "tradeando"
TRADEANDO_STATUS_TOOL = "tradeando_status"
TRADEANDO_TODAY_TOOL = "tradeando_today"
MAX_DUE_SHOWN = 30


def _engine(context: ContextTypes.DEFAULT_TYPE) -> Any:
    return context.bot_data.get("proactivity_engine")


def finance_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Sincronizar todo", callback_data=FIN_SYNC_CALLBACK),
                InlineKeyboardButton("📊 Actualizar", callback_data=FIN_UPDATE_CALLBACK),
            ]
        ]
    )


async def wealth_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/patrimonio: patrimonio neto y KPIs de Folio, con «Sincronizar todo» y «Actualizar»."""
    msg = update.effective_message
    if not msg:
        return
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await msg.reply_text("❌ Las herramientas de finanzas no están disponibles.")
        return
    await msg.reply_text(
        await update_wealth(mcp_manager), parse_mode=ParseMode.HTML, reply_markup=finance_keyboard()
    )


async def spending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gastos: gastos del mes en curso frente al mismo tramo del anterior (Folio)."""
    msg = update.effective_message
    if not msg:
        return
    today = datetime.now(_user_tz(context)).date()
    section = await monthly_spending_section(context.bot_data.get("mcp_manager"), today)
    if not section:
        await msg.reply_text(
            "💳 <b>Gastos del mes</b>\n⚠️ No he podido consultar Folio ahora.",
            parse_mode=ParseMode.HTML,
        )
        return
    await send_safe_reply(update, section)


def format_due_list(text: str, today: Any) -> str:
    """Vencimientos vigentes ordenados por fecha y cuántas líneas no se han entendido."""
    items, invalid = parse_due_dates(text, today)
    items = sorted(items, key=lambda item: (item.due, item.title.lower()))
    lines = ["📅 <b>Vencimientos</b>"]
    if not items:
        lines.append("No hay vencimientos pendientes en VENCIMIENTOS.md.")
    for item in items[:MAX_DUE_SHOWN]:
        lines.append(f"• <b>{escape_html(item.title)}</b> · {describe_due(item, today)}")
    if len(items) > MAX_DUE_SHOWN:
        lines.append(f"… y {len(items) - MAX_DUE_SHOWN} más.")
    if invalid:
        lines.append(
            f"⚠️ {invalid} línea(s) de VENCIMIENTOS.md no se entienden "
            "(formato: <code>- AAAA-MM-DD | título</code>)."
        )
    return "\n".join(lines)


async def due_dates_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/vencimientos: lista de `VENCIMIENTOS.md` con los días que faltan."""
    msg = update.effective_message
    if not msg:
        return
    memory = getattr(_engine(context), "long_term_memory", None)
    if memory is None:
        await msg.reply_text("❌ La memoria del vault no está disponible.")
        return
    try:
        text = await asyncio.to_thread(memory.read_due_dates)
    except OSError as err:
        logger.warning("/vencimientos: no se pudo leer el fichero (%s).", type(err).__name__)
        await msg.reply_text("⚠️ No he podido leer VENCIMIENTOS.md.")
        return
    today = datetime.now(_user_tz(context)).date()
    await msg.reply_text(format_due_list(text, today), parse_mode=ParseMode.HTML)


def _json(raw: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(raw, Mapping):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(unwrap_external_content(raw))
    except ValueError:
        return None
    return data if isinstance(data, Mapping) else None


def format_tradeando_block(
    status: Optional[Mapping[str, Any]], today: Optional[Mapping[str, Any]]
) -> str:
    """Bloque de `/mercados` con el estado del bot de Tradeando y su sesión de hoy."""
    lines = ["📈 <b>Tradeando</b>"]
    if status is None:
        lines.append("⚠️ No he podido consultar el bot.")
        return "\n".join(lines)
    raw_health = status.get("health")
    health: Mapping[str, Any] = raw_health if isinstance(raw_health, Mapping) else {}
    if health.get("alert"):
        lines.append(f"⚠️ {escape_html(str(health.get('problem') or 'No responde')[:200])}")
    elif health.get("ok"):
        lines.append("✅ Funciona con normalidad.")
    elif health.get("info"):
        lines.append(f"ℹ️ {escape_html(str(health.get('info'))[:200])}")
    symbols = status.get("symbols")
    for symbol, snap in symbols.items() if isinstance(symbols, Mapping) else []:
        if not isinstance(snap, Mapping):
            continue
        position = "posición abierta" if snap.get("position") else "sin posición"
        lines.append(f"• <b>{escape_html(str(symbol)[:10])}</b>: {position}")
    if today is not None:
        raw_events = today.get("events")
        events: List[Any] = raw_events if isinstance(raw_events, list) else []
        pnl = today.get("pnl_cash_net")
        session = f"Hoy: {len(events)} aviso(s)"
        if isinstance(pnl, (int, float)) and not isinstance(pnl, bool):
            sign = "+" if pnl > 0 else "−" if pnl < 0 else ""
            session += f" · P&amp;L neto {sign}{spanish_number(abs(float(pnl)), 2)} $"
        lines.append(session + ".")
    return "\n".join(lines)


async def _tradeando_block(mcp_manager: Any) -> Optional[str]:
    if not mcp_manager or not mcp_manager.has_tool(TRADEANDO_STATUS_TOOL):
        return None
    try:
        status = _json(await mcp_manager.call_json(TRADEANDO_STATUS_TOOL))
    except Exception as err:
        logger.info("/mercados: Tradeando no respondió (%s).", type(err).__name__)
        status = None
    today = None
    if status is not None and mcp_manager.has_tool(TRADEANDO_TODAY_TOOL):
        try:
            today = _json(await mcp_manager.call_json(TRADEANDO_TODAY_TOOL))
        except Exception as err:
            logger.info("/mercados: sin la sesión de hoy (%s).", type(err).__name__)
    return format_tradeando_block(status, today)


async def _stocks_block(settings: Any) -> Optional[str]:
    if settings is None or not stocks200wma.is_configured(settings):
        return None
    try:
        status = await asyncio.to_thread(stocks200wma.load_status, settings)
    except stocks200wma.StocksDbError as err:
        return f"📐 <b>200 WMA</b>\n⚠️ {escape_html(str(err))}"
    except Exception as err:
        logger.info("/mercados: stocks200WMA no disponible (%s).", type(err).__name__)
        return "📐 <b>200 WMA</b>\n⚠️ No he podido leer la base de datos del bot."
    return stocks200wma.format_market_block(status)


async def markets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/mercados: Tradeando y medias de 200 semanas, solo datos de tus bots."""
    msg = update.effective_message
    if not msg:
        return
    blocks: List[str] = [
        block
        for block in (
            await _tradeando_block(context.bot_data.get("mcp_manager")),
            await _stocks_block(getattr(_engine(context), "settings", None)),
        )
        if block
    ]
    if not blocks:
        await msg.reply_text("📊 No hay ningún bot de mercados configurado.")
        return
    blocks.append("<i>Solo datos de tus bots: no es una recomendación.</i>")
    await msg.reply_text("\n\n".join(blocks), parse_mode=ParseMode.HTML)


async def health_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/salud: resumen del reloj de anoche y de los últimos 7 días (calculado en código)."""
    msg = update.effective_message
    if not msg:
        return
    db_path = context.bot_data.get("db_path")
    if not db_path:
        await msg.reply_text("❌ Los datos del reloj no están disponibles.")
        return
    tz = _user_tz(context)
    today = datetime.now(tz).date()
    night = await night_summary(db_path, today, tz)
    week = await week_summary(db_path, today, tz)
    if not night and not week:
        await msg.reply_text("⌚ Aún no hay datos recientes del reloj.")
        return
    parts = ["⌚ **Salud**"]
    if night:
        parts.append(f"**Anoche y ayer**\n{night}")
    if week:
        parts.append(f"**Últimos 7 días frente a los 7 anteriores**\n{week}")
    await send_safe_reply(update, "\n\n".join(parts))
