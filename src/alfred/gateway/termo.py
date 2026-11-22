"""Formato y control directo del termo (`wiz-termo-pvpc`) sin pasar por el LLM (ADR-025)."""

import json
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from alfred.gateway.formatting import escape_html

TERMO_CMD_PREFIX = "termo_cmd:"
TERMO_ASK_PREFIX = "termo_ask:"
TERMO_OFF_OK_PREFIX = "termo_off_ok:"

_DURATION_RE = re.compile(r"^(\d+)\s*(m|min|h|d)?$", re.IGNORECASE)

TERMO_USAGE_HTML = (
    "🚿 <b>Uso de /termo</b>\n"
    "• <code>/termo</code> — estado actual, próxima ventana y botones rápidos\n"
    "• <code>/termo auto</code> — volver al plan automático\n"
    "• <code>/termo boost [min|Xh]</code> — calentar ahora (por defecto 120 min, ej. <code>/termo boost 1h</code>)\n"
    "• <code>/termo off &lt;hoy|Xh|Xd|ISO&gt;</code> — desactivar con fecha de fin obligatoria "
    "(ej. <code>/termo off hoy</code> o <code>/termo off 24h</code>)"
)


def _parse_iso(raw: Any, tz: ZoneInfo) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=tz)).astimezone(tz)


def parse_termo_json(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parsea la respuesta JSON de `termo_estado` / `termo_plan` / `termo_modo`."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def format_termo_status(
    status: Dict[str, Any],
    plan: Optional[Dict[str, Any]],
    tz: ZoneInfo,
    now: Optional[datetime] = None,
) -> str:
    """Construye la tarjeta HTML de estado del termo directamente desde el JSON del demonio."""
    local_now = (_parse_iso(status.get("ahora"), tz) or now or datetime.now(tz)).astimezone(tz)
    today = local_now.date()

    modo = str(status.get("modo") or "desconocido").strip().lower()
    until = _parse_iso(status.get("modo_hasta"), tz)
    modo_icons = {"auto": "🔄", "boost": "🔥", "on": "⚡", "off": "⛔"}
    modo_txt = f"{modo_icons.get(modo, '🚿')} <b>{escape_html(modo)}</b>"
    if until is not None:
        modo_txt += f" hasta el <code>{until:%d/%m %H:%M}</code>"
    elif modo == "off":
        modo_txt += " ⚠️ <i>sin fecha de fin</i>"

    raw_plug = status.get("enchufe")
    enchufe: Dict[str, Any] = raw_plug if isinstance(raw_plug, dict) else {}
    responde = enchufe.get("responde")
    encendido = enchufe.get("encendido")
    if responde is False:
        plug_txt = "⚠️ Sin respuesta"
    elif encendido is True:
        plug_txt = "🟢 Encendido"
    elif encendido is False:
        plug_txt = "⚪ Apagado"
    else:
        plug_txt = "❓ Desconocido"
    motivo = str(status.get("motivo") or "").strip()
    if motivo:
        plug_txt += f" (<i>{escape_html(motivo)}</i>)"

    lines = [
        "🚿 <b>Termo</b>",
        f"• <b>Modo:</b> {modo_txt}",
        f"• <b>Enchufe:</b> {plug_txt}",
    ]

    next_window = _next_window_text(status.get("ventanas"), local_now, tz)
    lines.append(f"• <b>Próxima ventana:</b> {next_window}")

    showers_txt = _today_showers_text(plan, today)
    if showers_txt:
        lines.append(f"• <b>Duchas de hoy:</b> {showers_txt}")

    incidents = status.get("incidencias_abiertas")
    if isinstance(incidents, list) and incidents:
        joined = ", ".join(escape_html(str(item)) for item in incidents[:3])
        lines.append(f"• <b>Incidencias:</b> ⚠️ {joined}")

    return "\n".join(lines)


def _next_window_text(raw_windows: Any, local_now: datetime, tz: ZoneInfo) -> str:
    if not isinstance(raw_windows, list):
        return "Sin ventanas previstas"
    candidates: List[Tuple[datetime, datetime, str]] = []
    for item in raw_windows:
        if not isinstance(item, dict):
            continue
        start = _parse_iso(item.get("inicio"), tz)
        end = _parse_iso(item.get("fin"), tz)
        if start is None or end is None or end <= local_now:
            continue
        tramo = str(item.get("tramo") or "calentamiento").strip()
        candidates.append((start, end, tramo))
    if not candidates:
        return "Sin ventanas previstas"
    start, end, tramo = min(candidates, key=lambda c: c[0])
    if start <= local_now < end:
        return f"⚡ En curso hasta las <code>{end:%H:%M}</code> ({escape_html(tramo)})"
    offset = (start.date() - local_now.date()).days
    day_label = {0: "hoy", 1: "mañana"}.get(offset, f"{start:%d/%m}")
    return f"<code>{start:%H:%M}–{end:%H:%M}</code> ({day_label} — {escape_html(tramo)})"


def _today_showers_text(plan: Optional[Dict[str, Any]], today: Any) -> Optional[str]:
    if not isinstance(plan, dict) or not isinstance(plan.get("dias"), list):
        return None
    entry = next(
        (d for d in plan["dias"] if isinstance(d, dict) and d.get("fecha") == today.isoformat()),
        None,
    )
    if not entry or not isinstance(entry.get("duchas"), list):
        return None
    parts: List[str] = []
    for shower in sorted(entry["duchas"], key=lambda s: str(s.get("hora") or "")):
        hora = escape_html(str(shower.get("hora") or "?"))
        if shower.get("omitida"):
            parts.append(f"<s>{hora}</s> (omitida)")
        else:
            parts.append(f"<code>{hora}</code>")
    return " · ".join(parts) if parts else None


def end_of_today(now: datetime, tz: ZoneInfo) -> datetime:
    """Medianoche siguiente (00:00 de mañana): omite el resto de hoy sin tocar mañana."""
    local_now = now.astimezone(tz)
    tomorrow = local_now.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, tzinfo=tz)


def parse_termo_args(
    args: Sequence[str], now: datetime, tz: ZoneInfo
) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """Interpreta `/termo ...` → `(tool_args, error_html, needs_confirm)`."""
    if not args or args[0].lower() in ("estado", "status"):
        return None, None, False

    local_now = now.astimezone(tz)
    cmd = args[0].lower()

    if cmd == "auto":
        return {"modo": "auto"}, None, False

    if cmd == "boost":
        minutes = 120
        if len(args) >= 2:
            parsed = _parse_boost_minutes(args[1])
            if parsed is None:
                return (
                    None,
                    "⚠️ Duración de boost no válida (usa entre 15 y 360 min, ej. <code>/termo boost 60</code> o <code>/termo boost 2h</code>).",
                    False,
                )
            minutes = parsed
        return {"modo": "boost", "minutos": minutes}, None, False

    if cmd == "off":
        if len(args) < 2:
            return (
                None,
                "⚠️ El modo <b>off</b> exige fecha de fin para evitar quedarte sin agua caliente.\n"
                "Usa por ejemplo <code>/termo off hoy</code>, <code>/termo off 24h</code> o "
                "<code>/termo off 2026-11-24T08:00</code>.",
                False,
            )
        hasta = _parse_off_until(args[1], local_now, tz)
        if hasta is None:
            return (
                None,
                "⚠️ Fecha o duración no válida (debe ser futura). Ejemplos: <code>hoy</code>, "
                "<code>12h</code>, <code>24h</code>, <code>2d</code> o <code>2026-11-24T08:00</code>.",
                False,
            )
        return {"modo": "off", "hasta": hasta.isoformat(timespec="minutes")}, None, True

    return None, TERMO_USAGE_HTML, False


def _parse_boost_minutes(token: str) -> Optional[int]:
    match = _DURATION_RE.fullmatch(token.strip())
    if not match:
        return None
    amount = int(match.group(1))
    unit = (match.group(2) or "m").lower()
    if unit == "h":
        minutes = amount * 60
    elif unit in ("m", "min"):
        minutes = amount
    else:
        return None
    return minutes if 15 <= minutes <= 360 else None


def _parse_off_until(token: str, local_now: datetime, tz: ZoneInfo) -> Optional[datetime]:
    cleaned = token.strip()
    if cleaned.lower() == "hoy":
        return end_of_today(local_now, tz)
    match = _DURATION_RE.fullmatch(cleaned)
    if match and match.group(2):
        amount = int(match.group(1))
        unit = match.group(2).lower()
        if amount <= 0:
            return None
        if unit == "h" and amount <= 24 * 14:
            return local_now + timedelta(hours=amount)
        if unit == "d" and amount <= 14:
            return local_now + timedelta(days=amount)
        return None
    moment = _parse_iso(cleaned, tz)
    if moment is not None and moment > local_now:
        return moment
    return None


def build_termo_keyboard(now: datetime, tz: ZoneInfo) -> InlineKeyboardMarkup:
    """Teclado rápido del comando `/termo` (auto, boost, off con confirmación y actualizar)."""
    local_now = now.astimezone(tz)
    row1 = [
        InlineKeyboardButton("🔄 Auto", callback_data=f"{TERMO_CMD_PREFIX}auto"),
        InlineKeyboardButton("🔥 Boost 1h", callback_data=f"{TERMO_CMD_PREFIX}boost:60"),
        InlineKeyboardButton("🔥 Boost 2h", callback_data=f"{TERMO_CMD_PREFIX}boost:120"),
    ]
    row2: List[InlineKeyboardButton] = []
    if local_now.hour < 22:
        row2.append(
            InlineKeyboardButton("⛔ Off hoy", callback_data=f"{TERMO_ASK_PREFIX}off_today")
        )
    row2.append(InlineKeyboardButton("⛔ Off 24h", callback_data=f"{TERMO_ASK_PREFIX}off_24h"))
    row2.append(InlineKeyboardButton("↻ Actualizar", callback_data=f"{TERMO_CMD_PREFIX}refresh"))
    return InlineKeyboardMarkup([row1, row2])


def build_termo_off_confirm_keyboard(hasta_iso: str) -> InlineKeyboardMarkup:
    """Confirmación explícita de 1 toque antes de poner el termo en OFF."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Confirmar OFF", callback_data=f"{TERMO_OFF_OK_PREFIX}{hasta_iso}"
                ),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"{TERMO_CMD_PREFIX}refresh"),
            ]
        ]
    )
