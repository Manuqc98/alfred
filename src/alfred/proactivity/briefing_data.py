"""Datos del Morning Briefing y la Revisión Semanal preparados en código (ADR-024).

Incluye la previsión de Open-Meteo (gratuito, sin clave ni cuenta) y los bloques factuales de
agenda, tareas, correos validados por ID, Tradeando, «Casa y día» y resumen semanal. Así el LLM
solo se encarga del juicio cualitativo (priorizar correos, enfoque y focos) y no puede inventar
fechas, cifras ni avisos del termo.
"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parseaddr
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import httpx

from alfred.gateway.formatting import WEEKDAYS_SHORT, spanish_number

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_TIMEOUT_SECONDS = 10
# Probabilidad de lluvia a partir de la cual una hora cuenta como «lluvia probable»
RAIN_PROBABILITY_THRESHOLD = 50
TRADEANDO_SESSION_SHORT = "hoy hay sesión de mercado salvo festivo en EE. UU."

_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)

# Códigos de tiempo de la OMM que devuelve Open-Meteo (`weather_code`)
_WMO_DESCRIPTIONS: Dict[int, str] = {
    0: "despejado",
    1: "poco nuboso",
    2: "intervalos nubosos",
    3: "cubierto",
    45: "niebla",
    48: "niebla con cencellada",
    51: "llovizna débil",
    53: "llovizna",
    55: "llovizna intensa",
    56: "llovizna helada",
    57: "llovizna helada intensa",
    61: "lluvia débil",
    63: "lluvia",
    65: "lluvia fuerte",
    66: "lluvia helada",
    67: "lluvia helada fuerte",
    71: "nevada débil",
    73: "nevada",
    75: "nevada fuerte",
    77: "granos de nieve",
    80: "chubascos débiles",
    81: "chubascos",
    82: "chubascos fuertes",
    85: "chubascos de nieve",
    86: "chubascos de nieve fuertes",
    95: "tormenta",
    96: "tormenta con granizo",
    99: "tormenta con granizo fuerte",
}


async def fetch_forecast(
    latitude: float,
    longitude: float,
    timezone: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Previsión de hoy y mañana en Open-Meteo. Las coordenadas van redondeadas a 2 decimales (~1 km)."""
    params: Dict[str, Any] = {
        "latitude": round(latitude, 2),
        "longitude": round(longitude, 2),
        "timezone": timezone,
        "forecast_days": 2,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,precipitation_sum,wind_speed_10m_max"
        ),
        "hourly": "precipitation_probability",
    }
    async with httpx.AsyncClient(timeout=FORECAST_TIMEOUT_SECONDS, transport=transport) as client:
        response = await client.get(OPEN_METEO_URL, params=params)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict) or "daily" not in data:
        raise ValueError("respuesta inesperada de Open-Meteo")
    return data


def _hour_ranges(hours: Sequence[int]) -> str:
    """[14, 15, 16, 20] → «14–17 h, 20–21 h» (cada hora cubre hasta la siguiente)."""
    ranges: List[Tuple[int, int]] = []
    for hour in sorted(set(hours)):
        if ranges and ranges[-1][1] == hour:
            ranges[-1] = (ranges[-1][0], hour + 1)
        else:
            ranges.append((hour, hour + 1))
    return ", ".join(f"{start}–{end} h" for start, end in ranges)


def _at(values: Any, index: int) -> Any:
    return values[index] if isinstance(values, list) and index < len(values) else None


def format_forecast(data: Dict[str, Any], today: date) -> str:
    """Texto compacto de la previsión: una línea por día, con las horas de lluvia probable."""
    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}
    rain_hours: Dict[str, List[int]] = {}
    for moment, probability in zip(
        hourly.get("time") or [], hourly.get("precipitation_probability") or []
    ):
        if probability is not None and probability >= RAIN_PROBABILITY_THRESHOLD:
            rain_hours.setdefault(str(moment)[:10], []).append(int(str(moment)[11:13]))

    lines: List[str] = []
    for index, iso_day in enumerate(daily.get("time") or []):
        day = date.fromisoformat(iso_day)
        offset = (day - today).days
        label = {0: "Hoy", 1: "Mañana"}.get(offset, f"{day:%d/%m}")
        parts: List[str] = []
        code = _at(daily.get("weather_code"), index)
        if code is not None:
            parts.append(_WMO_DESCRIPTIONS.get(int(code), f"código de tiempo {code}"))
        low = _at(daily.get("temperature_2m_min"), index)
        high = _at(daily.get("temperature_2m_max"), index)
        if low is not None and high is not None:
            parts.append(f"de {spanish_number(low)} a {spanish_number(high)} °C")
        probability = _at(daily.get("precipitation_probability_max"), index)
        if probability is not None:
            rain = f"probabilidad de lluvia {spanish_number(probability)} %"
            amount = _at(daily.get("precipitation_sum"), index)
            if amount:
                rain += f" ({spanish_number(amount, 1)} mm)"
            parts.append(rain)
        wind = _at(daily.get("wind_speed_10m_max"), index)
        if wind is not None:
            parts.append(f"viento hasta {spanish_number(wind)} km/h")
        line = f"{label} ({_WEEKDAYS[day.weekday()]} {day:%d/%m}): " + ", ".join(parts) + "."
        if rain_hours.get(iso_day):
            line += f" Lluvia probable: {_hour_ranges(rain_hours[iso_day])}."
        lines.append(line)
    return "\n".join(lines) or "(sin previsión)"


# ------------------------------------------------------------------
# Helpers comunes: desencapsulado, JSON estricto y correos de Gmail
# ------------------------------------------------------------------


def unwrap_external_content(text: Optional[str]) -> str:
    """Extrae el cuerpo de un único bloque `<untrusted_external_content>` sin regex frágiles."""
    stripped = (text or "").strip()
    if stripped.startswith("<untrusted_external_content") and stripped.endswith(
        "</untrusted_external_content>"
    ):
        first_nl = stripped.find("\n")
        last_close = stripped.rfind("\n</untrusted_external_content>")
        if first_nl != -1 and last_close > first_nl:
            return stripped[first_nl + 1 : last_close]
    return stripped


def parse_llm_json(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    """Extrae un objeto JSON devuelto por el LLM (tolerando bloques ```json ... ```)."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    fenced = _CODE_FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(text[start : end + 1])
        except ValueError:
            return None
    return parsed if isinstance(parsed, dict) else None


def clean_inline(text: Any) -> str:
    """Colapsa saltos de línea y espacios redundantes para mantener viñetas limpias."""
    return " ".join(str(text or "").split())


def clean_sender(raw: str) -> str:
    """Devuelve el nombre legible del remitente («Banco <no-reply@x>» → «Banco»)."""
    name, addr = parseaddr(clean_inline(raw))
    label = clean_inline(name.strip('"').strip("'"))
    return label or clean_inline(addr) or clean_inline(raw) or "Remitente desconocido"


@dataclass(frozen=True)
class UnreadEmail:
    """Correo sin leer normalizado procedente de `gmail_list_unread`."""

    uid: str
    id: str
    thread_id: str
    sender: str
    subject: str
    date: str
    snippet: str


def parse_unread_emails(raw: Optional[str]) -> Optional[List[UnreadEmail]]:
    """Parsea la salida de `gmail_list_unread`. Devuelve None si hubo error o formato inválido."""
    if not raw:
        return None
    body = unwrap_external_content(raw)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("error"):
        return None
    raw_messages = data.get("messages")
    if raw_messages is None:
        return [] if data.get("count") == 0 else None
    if not isinstance(raw_messages, list):
        return None
    emails: List[UnreadEmail] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        msg_id = str(item.get("id") or "").strip()
        thread_id = str(item.get("thread_id") or item.get("threadId") or "").strip()
        uid = msg_id or thread_id
        if not uid:
            continue
        emails.append(
            UnreadEmail(
                uid=uid,
                id=msg_id,
                thread_id=thread_id,
                sender=clean_inline(item.get("from") or ""),
                subject=clean_inline(item.get("subject") or "(sin asunto)"),
                date=clean_inline(item.get("date") or ""),
                snippet=clean_inline(item.get("snippet") or "")[:240],
            )
        )
    return emails


def serialize_emails_for_llm(emails: Sequence[UnreadEmail]) -> str:
    """Versión compacta en JSON de correos sin leer para clasificación por ID."""
    payload = [
        {
            "id": email.uid,
            "thread_id": email.thread_id or email.uid,
            "from": email.sender,
            "subject": email.subject,
            "date": email.date,
            "snippet": email.snippet,
        }
        for email in emails
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def validate_email_picks(
    picks: Any, emails: Sequence[UnreadEmail]
) -> List[Tuple[UnreadEmail, str]]:
    """Valida que cada correo elegido por el LLM exista realmente y deduplica por hilo."""
    if not isinstance(picks, list):
        return []
    by_key: Dict[str, UnreadEmail] = {}
    for email in emails:
        by_key[email.uid] = email
        if email.id:
            by_key[email.id] = email
        if email.thread_id and email.thread_id not in by_key:
            by_key[email.thread_id] = email

    validated: List[Tuple[UnreadEmail, str]] = []
    seen_threads: set[str] = set()
    for item in picks:
        if not isinstance(item, dict):
            continue
        pick_id = str(item.get("id") or item.get("thread_id") or "").strip()
        matched = by_key.get(pick_id)
        if matched is None:
            continue
        dedup_key = matched.thread_id or matched.uid
        if dedup_key in seen_threads:
            continue
        seen_threads.add(dedup_key)
        reason = clean_inline(item.get("motivo") or item.get("reason") or "")[:180]
        validated.append((matched, reason))
    return validated


def format_email_bullets(picked: Sequence[Tuple[UnreadEmail, str]]) -> str:
    """Renderiza correos validados con el remitente y asunto reales de Gmail."""
    lines: List[str] = []
    for email, reason in picked:
        sender = clean_sender(email.sender)
        subject = email.subject
        if reason:
            lines.append(f"- **{sender}** — *{subject}*: {reason}")
        else:
            lines.append(f"- **{sender}** — *{subject}*")
    return "\n".join(lines)


# ------------------------------------------------------------------
# Calendario, tareas y Tradeando (Morning Briefing + Revisión Semanal)
# ------------------------------------------------------------------


def parse_calendar_events(raw: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Parsea la salida JSON de `gcal_list_events`, o None si falló."""
    if not raw:
        return None
    body = unwrap_external_content(raw)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        return [ev for ev in data["events"] if isinstance(ev, dict)]
    if isinstance(data, list):
        return [ev for ev in data if isinstance(ev, dict)]
    return None


def _parse_iso_dt(raw: Any, tz: ZoneInfo) -> Optional[datetime]:
    if not isinstance(raw, str) or "T" not in raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=tz)).astimezone(tz)


def _parse_iso_date(raw: Any) -> Optional[date]:
    if not isinstance(raw, str) or len(raw.strip()) < 10:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _event_days(
    event: Dict[str, Any], tz: ZoneInfo
) -> Tuple[Optional[date], Optional[date], Optional[datetime], Optional[datetime]]:
    """Devuelve `(first_day, last_day_inclusive, start_dt, end_dt)` de un evento."""
    start_raw = event.get("start")
    end_raw = event.get("end")
    start_dt = _parse_iso_dt(start_raw, tz)
    end_dt = _parse_iso_dt(end_raw, tz)
    if start_dt is not None:
        first = start_dt.date()
        last = first
        if end_dt is not None and end_dt > start_dt:
            # Un evento que acaba exactamente a las 00:00 pertenece al día anterior
            adjusted_end = (
                end_dt - timedelta(seconds=1)
                if end_dt.hour == 0 and end_dt.minute == 0 and end_dt.second == 0
                else end_dt
            )
            last = max(first, adjusted_end.date())
        return first, last, start_dt, end_dt
    start_day = _parse_iso_date(start_raw)
    if start_day is None:
        return None, None, None, None
    end_date = _parse_iso_date(end_raw)
    # En Google Calendar el `end` de todo el día es exclusivo
    last = (end_date - timedelta(days=1)) if (end_date and end_date > start_day) else start_day
    return start_day, last, None, None


def format_day_events(
    events: Optional[List[Dict[str, Any]]],
    day: date,
    tz: ZoneInfo,
    *,
    empty_text: str = "Sin eventos programados hoy.",
) -> str:
    """Formatea los eventos de un día concreto (primero todo el día, luego por hora)."""
    if events is None:
        return "- ⚠️ Google Calendar no disponible."
    all_day: List[str] = []
    timed: List[Tuple[datetime, str]] = []
    for event in events:
        if event.get("status") == "cancelled":
            continue
        first, last, start_dt, end_dt = _event_days(event, tz)
        if first is None or last is None or not (first <= day <= last):
            continue
        summary = clean_inline(event.get("summary") or "(Sin título)")
        location = clean_inline(event.get("location") or "")
        loc_suffix = f" ({location})" if location else ""
        if start_dt is None:
            all_day.append(f"- Todo el día — **{summary}**{loc_suffix}")
        else:
            if start_dt.date() == day:
                if end_dt is not None and end_dt.date() == day and end_dt > start_dt:
                    time_label = f"{start_dt:%H:%M}–{end_dt:%H:%M}"
                else:
                    time_label = f"{start_dt:%H:%M}"
            else:
                time_label = (
                    f"hasta {end_dt:%H:%M}" if (end_dt and end_dt.date() == day) else "en curso"
                )
            timed.append((start_dt, f"- **{time_label}** — {summary}{loc_suffix}"))
    timed.sort(key=lambda item: item[0])
    lines = sorted(all_day) + [line for _, line in timed]
    return "\n".join(lines) or f"- {empty_text}"


def format_range_events(
    events: Optional[List[Dict[str, Any]]],
    start_day: date,
    end_day: date,
    tz: ZoneInfo,
    *,
    empty_text: str = "Sin eventos en este tramo.",
    max_items: int = 15,
) -> str:
    """Formatea eventos comprendidos en `[start_day, end_day]` en orden cronológico."""
    if events is None:
        return "- ⚠️ Google Calendar no disponible."
    entries: List[Tuple[date, int, str, str]] = []
    for event in events:
        if event.get("status") == "cancelled":
            continue
        first, last, start_dt, _ = _event_days(event, tz)
        if first is None or last is None or last < start_day or first > end_day:
            continue
        shown_day = max(first, start_day)
        summary = clean_inline(event.get("summary") or "(Sin título)")
        day_label = f"{WEEKDAYS_SHORT[shown_day.weekday()]} {shown_day:%d/%m}"
        if start_dt is not None and start_dt.date() == shown_day:
            sort_time = f"{start_dt:%H:%M}"
            line = f"- **{day_label} {sort_time}** — {summary}"
            entries.append((shown_day, 1, sort_time, line))
        else:
            line = f"- **{day_label}** — {summary}"
            entries.append((shown_day, 0, "", line))
    entries.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    if not entries:
        return f"- {empty_text}"
    lines = [item[3] for item in entries[:max_items]]
    if len(entries) > max_items:
        lines.append(f"- … y {len(entries) - max_items} eventos más.")
    return "\n".join(lines)


def parse_tasks(raw: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Parsea la salida JSON de `gtasks_list_tasks`, o None si falló."""
    if not raw:
        return None
    body = unwrap_external_content(raw)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        return [task for task in data["tasks"] if isinstance(task, dict)]
    if isinstance(data, list):
        return [task for task in data if isinstance(task, dict)]
    return None


def format_today_tasks(tasks: Optional[List[Dict[str, Any]]], today: date) -> List[str]:
    """Tareas pendientes que vencen hoy o ya vencidas (omite las de días futuros)."""
    if tasks is None:
        return ["- ⚠️ Google Tasks no disponible."]
    due_items: List[Tuple[date, str]] = []
    for task in tasks:
        if task.get("status") == "completed":
            continue
        due_day = _parse_iso_date(task.get("due"))
        if due_day is None or due_day > today:
            continue
        title = clean_inline(task.get("title") or "(Sin título)")
        if due_day < today:
            line = f"- ⚠️ **{title}** (vencida el {due_day:%d/%m})"
        else:
            line = f"- 📌 **{title}** (vence hoy)"
        due_items.append((due_day, line))
    due_items.sort(key=lambda item: (item[0], item[1]))
    return [line for _, line in due_items]


def format_weekly_tasks(
    tasks: Optional[List[Dict[str, Any]]],
    week_start: date,
    today: date,
    tz: ZoneInfo,
) -> str:
    """Resumen determinista de tareas completadas esta semana y pendientes."""
    if tasks is None:
        return "- ⚠️ Google Tasks no disponible."
    completed: List[str] = []
    pending: List[Tuple[int, date, str]] = []
    for task in tasks:
        title = clean_inline(task.get("title") or "(Sin título)")
        if task.get("status") == "completed":
            done_dt = _parse_iso_dt(task.get("completed") or task.get("updated"), tz)
            done_day = (
                done_dt.date()
                if done_dt
                else _parse_iso_date(task.get("completed") or task.get("updated"))
            )
            if done_day is not None and week_start <= done_day <= today:
                completed.append(f"- ✅ {title} ({done_day:%d/%m})")
            continue
        due_day = _parse_iso_date(task.get("due"))
        if due_day is not None and due_day < today:
            pending.append((0, due_day, f"- ⚠️ **{title}** (vencida el {due_day:%d/%m})"))
        elif due_day is not None:
            pending.append((1, due_day, f"- 📌 {title} (vence {due_day:%d/%m})"))
        else:
            pending.append((2, date.max, f"- 📌 {title}"))
    pending.sort(key=lambda item: (item[0], item[1], item[2]))
    blocks: List[str] = []
    if completed:
        blocks.append("**Completadas esta semana:**\n" + "\n".join(completed[:12]))
    if pending:
        lines = [item[2] for item in pending[:12]]
        if len(pending) > 12:
            lines.append(f"- … y {len(pending) - 12} pendientes más.")
        blocks.append("**Pendientes:**\n" + "\n".join(lines))
    return "\n".join(blocks) or "- Sin tareas registradas."


def format_tradeando_line(
    raw_yesterday: Optional[str], *, has_session_today: bool
) -> Optional[str]:
    """Resumen exacto de Tradeando (ayer + sesión de hoy) sin recalcular cifras."""
    parts: List[str] = []
    if raw_yesterday is not None:
        body = unwrap_external_content(raw_yesterday)
        try:
            report = json.loads(body)
        except ValueError:
            report = None
        if not isinstance(report, dict) or report.get("error"):
            parts.append("ayer no disponible")
        else:
            closed = int(report.get("closed_trades") or 0)
            events = report.get("events") if isinstance(report.get("events"), list) else []
            pnl_raw = report.get("pnl_cash_net")
            if closed > 0:
                noun = "operación cerrada" if closed == 1 else "operaciones cerradas"
                if isinstance(pnl_raw, (int, float)) and not isinstance(pnl_raw, bool):
                    sign = "+" if pnl_raw > 0 else ("-" if pnl_raw < 0 else "")
                    pnl_txt = f"{sign}{spanish_number(abs(float(pnl_raw)), 2)} $"
                    parts.append(f"ayer {closed} {noun} ({pnl_txt})")
                else:
                    parts.append(f"ayer {closed} {noun}")
            elif events:
                noun = "aviso" if len(events) == 1 else "avisos"
                parts.append(f"ayer {len(events)} {noun} sin operaciones cerradas")
            else:
                parts.append("ayer sin operaciones")
    if has_session_today:
        parts.append(TRADEANDO_SESSION_SHORT)
    if not parts:
        return None
    line = "Tradeando: " + "; ".join(parts)
    return line if line.endswith(".") else f"{line}."


def format_casa_y_dia(
    forecast_text: Optional[str],
    termo_line: Optional[str],
    tradeando_line: Optional[str],
) -> Optional[str]:
    """Construye el bloque «Casa y día» exclusivamente con los datos presentes."""
    lines: List[str] = []
    if forecast_text and forecast_text.strip() and forecast_text.strip() != "(sin previsión)":
        today_weather = forecast_text.strip().splitlines()[0]
        lines.append(f"- 🌤️ {today_weather}")
    if termo_line and termo_line.strip():
        lines.append(f"- 🚿 {termo_line.strip()}")
    if tradeando_line and tradeando_line.strip():
        lines.append(f"- 📈 {tradeando_line.strip()}")
    if not lines:
        return None
    return "🏠 **Casa y día**\n" + "\n".join(lines)


def assemble_morning_briefing(
    today: date,
    *,
    events_section: str,
    task_lines: Sequence[str],
    email_picks: Sequence[Tuple[UnreadEmail, str]],
    gmail_error: bool,
    focus_text: Optional[str],
    casa_section: Optional[str],
) -> str:
    """Ensambla el Morning Briefing híbrido: bloques factuales en código + enfoque de IA."""
    header = f"☀️ **Morning Briefing — {_WEEKDAYS[today.weekday()]} {today:%d/%m}**"
    agenda_body = events_section
    if task_lines:
        agenda_body = f"{agenda_body}\n" + "\n".join(task_lines)
    sections = [header, f"📅 **Agenda del día**\n{agenda_body}"]

    if email_picks:
        sections.append(f"📬 **Correos importantes**\n{format_email_bullets(email_picks)}")
    elif gmail_error:
        sections.append("📬 **Correos**\n- ⚠️ Gmail no disponible.")

    if focus_text and focus_text.strip():
        sections.append(f"🎯 **Enfoque del día**\n{focus_text.strip()}")

    if casa_section:
        sections.append(casa_section)
    return "\n\n".join(sections)


_NUMBERED_ITEM_RE = re.compile(r"^\s*1[.)]\s", re.MULTILINE)


def _strip_leading_heading(text: str) -> str:
    """Quita encabezados o introducciones previas a una lista numerada ya titulada por código."""
    stripped = text.strip()
    match = _NUMBERED_ITEM_RE.search(stripped)
    if match and match.start() > 0:
        return stripped[match.start() :].strip()
    return stripped


def assemble_weekly_review(
    week_start: date,
    today: date,
    *,
    workouts_section: str,
    past_events_section: str,
    next_events_section: str,
    tasks_section: str,
    inbox_section: str,
    focuses_text: Optional[str],
    spending_section: Optional[str] = None,
) -> str:
    """Ensambla la Revisión Semanal híbrida: hechos en código + 3 focos de IA.

    `spending_section` (gastos del mes de Folio) ya viene formateado y no pasa por el LLM.
    """
    if past_events_section.strip() == next_events_section.strip() and "⚠️" in past_events_section:
        agenda_section = f"📅 **Agenda**\n{past_events_section.strip()}"
    else:
        agenda_section = (
            f"📅 **Agenda**\n**Esta semana:**\n{past_events_section}\n"
            f"**Próxima semana:**\n{next_events_section}"
        )
    sections = [
        f"🗓️ **Revisión Semanal — semana del {week_start:%d/%m} al {today:%d/%m}**",
        f"🏋️ **Entrenos (últimos 7 días)**\n{workouts_section}",
        agenda_section,
        f"✅ **Tareas**\n{tasks_section}",
        f"📥 **Inbox de la semana**\n{inbox_section}",
    ]
    if spending_section:
        sections.append(spending_section)
    if focuses_text and focuses_text.strip():
        clean_focuses = _strip_leading_heading(focuses_text)
        sections.append(f"🎯 **Focos para la próxima semana**\n{clean_focuses}")
    return "\n\n".join(sections)


_DAY_PREFIX_RE = re.compile(
    r"^(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo"
    r"|lun|mar|mi[eé]|jue|vie|s[aá]b|dom)"
    r"(?:\s+\d{1,2}/\d{1,2})?\s*[—–\-:]\s*",
    re.IGNORECASE,
)
_DUPLICATE_DAY_PREFIX_RE = re.compile(
    r"^((?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\s+\d{1,2}/\d{1,2}\s*[—–\-:]\s*)\1+",
    re.IGNORECASE,
)


def workouts_sql(monday: date) -> str:
    """Consulta SQL de solo lectura con los entrenos registrados desde `monday`."""
    return (
        "SELECT workout_date, title, duration_minutes, total_sets, total_volume_kg "
        f"FROM workouts WHERE workout_date >= '{monday.isoformat()}' ORDER BY start_time"
    )


def parse_sql_rows(raw: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Extrae las filas JSON de `hevy_query_sql`, o None si la consulta falló."""
    if not raw:
        return None
    body = unwrap_external_content(raw)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        return [row for row in data["rows"] if isinstance(row, dict)]
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _strip_day_prefixes(text: Any) -> str:
    cleaned = _DUPLICATE_DAY_PREFIX_RE.sub(r"\1", " ".join(str(text or "").split()))
    while True:
        stripped = _DAY_PREFIX_RE.sub("", cleaned, count=1).strip()
        if stripped == cleaned or not stripped:
            break
        cleaned = stripped
    return cleaned


def format_week_workouts(
    rows: Optional[List[Dict[str, Any]]],
    *,
    empty_text: str = "Sin entrenamientos registrados esta semana.",
) -> str:
    """Lista determinista de sesiones registradas en Hevy para la Revisión Semanal."""
    if rows is None:
        return "- ⚠️ No he podido consultar los entrenamientos de Hevy."
    if not rows:
        return f"- {empty_text}"

    lines: List[str] = []
    for row in rows:
        raw_date = str(row.get("workout_date") or "").strip()
        try:
            day = date.fromisoformat(raw_date[:10])
            day_label = f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d/%m}"
        except ValueError:
            day_label = raw_date or "Fecha desconocida"
        title = _strip_day_prefixes(row.get("title") or "Entreno")
        stats: List[str] = []
        duration = _as_float(row.get("duration_minutes"))
        if duration is not None and duration > 0:
            stats.append(f"{int(round(duration))} min")
        sets = _as_float(row.get("total_sets"))
        if sets is not None and sets > 0:
            stats.append(f"{int(round(sets))} series")
        volume = _as_float(row.get("total_volume_kg"))
        if volume is not None and volume > 0:
            stats.append(f"{spanish_number(volume)} kg")
        suffix = f": {' · '.join(stats)}" if stats else ""
        lines.append(f"- **{day_label} — {title}**{suffix}")
    return "\n".join(lines)
