"""Duchas que el termo no necesita calentar: tras un vóley o un gimnasio, el usuario se ducha allí.

Todo en código y sin LLM (ADR-020): se buscan en el calendario de hoy los eventos con hora cuyo
título lleve alguna de las palabras configuradas y se omiten en wiz-termo-pvpc todas las duchas de
ese día menos la primera, la de la mañana. Los eventos de todo el día (cumpleaños, festivos) no
cuentan.
"""

import json
import re
import unicodedata
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Las horas vuelven al termo y van al briefing: solo se aceptan con esta forma
_HOUR = re.compile(r"[0-2]\d:[0-5]\d")


def normalize(text: str) -> str:
    """Minúsculas y sin tildes, para que «vóley» y «voley» coincidan."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def parse_keywords(raw: str) -> List[str]:
    return [word for word in (normalize(part).strip() for part in raw.split(",")) if word]


def first_matching_event(
    raw_events: str, day: date, tz: ZoneInfo, keywords: List[str]
) -> Optional[Tuple[datetime, str]]:
    """Inicio del primer evento con hora de `day` cuyo título lleva alguna palabra clave, y esa palabra.

    Lanza ValueError si `gcal_list_events` no devolvió la lista de eventos esperada.
    """
    data = json.loads(raw_events)
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError("respuesta inesperada del calendario")
    found: List[Tuple[datetime, str]] = []
    for event in data["events"]:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        start = str(event.get("start") or "")
        # Sin hora es un evento de todo el día
        if "T" not in start:
            continue
        moment = datetime.fromisoformat(start)
        moment = (moment if moment.tzinfo else moment.replace(tzinfo=tz)).astimezone(tz)
        title = normalize(str(event.get("summary") or ""))
        word = next((word for word in keywords if word in title), None)
        if moment.date() == day and word:
            found.append((moment, word))
    return min(found) if found else None


def showers_to_skip(raw_plan: str, day: date) -> List[str]:
    """Horas (HH:MM) de las duchas de `day` en `termo_plan` menos la primera, sin omitir aún.

    El entreno puede empezar a la misma hora que la ducha de la noche, o después: lo que cuenta
    es que ese día el usuario se ducha fuera y en casa solo le hace falta la de la mañana.

    Lanza ValueError si el plan no trae ese día con sus duchas.
    """
    data: Dict[str, Any] = json.loads(raw_plan)
    entry = next(
        (
            d
            for d in data.get("dias") or []
            if isinstance(d, dict) and d.get("fecha") == day.isoformat()
        ),
        None,
    )
    if entry is None or not isinstance(entry.get("duchas"), list):
        raise ValueError("el plan del termo no trae las duchas del día")
    showers = sorted(
        (str(shower.get("hora") or ""), bool(shower.get("omitida"))) for shower in entry["duchas"]
    )
    if not all(_HOUR.fullmatch(hour) for hour, _ in showers):
        raise ValueError("el plan del termo trae una hora con otro formato")
    return [hour for hour, omitted in showers[1:] if not omitted]


def _state_for(state: Optional[str], day: date) -> Dict[str, Any]:
    """Estado guardado de las duchas omitidas, si es de `day` y se puede leer."""
    try:
        data = json.loads(state or "")
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("date") != day.isoformat():
        return {}
    return data


def handled_today(state: Optional[str], day: date) -> bool:
    """Si ya se omitió alguna ducha hoy: solo se hace una vez al día."""
    return bool(_state_for(state, day).get("showers"))


def briefing_note(state: Optional[str], day: date) -> Optional[str]:
    """Línea para el briefing con las duchas que se omitieron hoy, o None."""
    data = _state_for(state, day)
    showers = [str(hour) for hour in data.get("showers") or [] if _HOUR.fullmatch(str(hour))]
    if not showers:
        return None
    hours = " y ".join(showers)
    plural = "s" if len(showers) > 1 else ""
    event = data.get("event")
    when = f"a las {event} " if isinstance(event, str) and _HOUR.fullmatch(event) else ""
    return (
        f"Termo: hoy no calienta para la{plural} ducha{plural} de las {hours}, porque {when}hay "
        "un entreno o un partido en el calendario. Si cambian los planes, el usuario puede pedir "
        "que la recupere."
    )


def _parse_iso(raw: Any, tz: ZoneInfo) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=tz)).astimezone(tz)


def off_briefing_note(status: Dict[str, Any], tz: ZoneInfo) -> Optional[str]:
    """Aviso para el briefing si el termo está en modo OFF, o None."""
    if not isinstance(status, dict) or status.get("modo") != "off":
        return None
    until = _parse_iso(status.get("modo_hasta"), tz)
    if until is not None:
        return (
            f"Termo: ⚠️ está en modo OFF hasta el {until:%d/%m %H:%M}, así que no calienta "
            "para las duchas hasta entonces."
        )
    return (
        "Termo: ⚠️ está en modo OFF sin fecha de fin, así que no ha calentado esta mañana "
        "ni calentará hasta volver a auto."
    )


def off_night_warning(
    status: Dict[str, Any],
    now: datetime,
    tz: ZoneInfo,
    *,
    evening_hour: int = 21,
    horizon_hours: int = 16,
) -> Optional[str]:
    """Aviso proactivo si el modo OFF va a impedir calentar para la próxima ducha.

    Sin fecha de fin (`modo_hasta` ausente) avisa cuanto antes; con fecha de fin, avisa por la
    noche (a partir de `evening_hour`) si bloquea una ventana prevista en las próximas horas.
    """
    if not isinstance(status, dict) or status.get("modo") != "off":
        return None
    local_now = now.astimezone(tz)
    until = _parse_iso(status.get("modo_hasta"), tz)

    blocked: Optional[Tuple[datetime, datetime, str]] = None
    for window in status.get("ventanas") or []:
        if not isinstance(window, dict):
            continue
        start = _parse_iso(window.get("inicio"), tz)
        end = _parse_iso(window.get("fin"), tz)
        if start is None or end is None or end <= local_now:
            continue
        if until is not None and until <= start:
            continue
        tramo = str(window.get("tramo") or "la próxima ducha")
        if blocked is None or start < blocked[0]:
            blocked = (start, end, tramo)

    if until is None:
        if blocked is not None:
            start, end, tramo = blocked
            return (
                f"⚠️ El termo está en modo OFF sin fecha de fin y no calentará para {tramo} "
                f"({start:%H:%M}–{end:%H:%M}). Si quieres agua caliente, pásalo a auto."
            )
        return (
            "⚠️ El termo está en modo OFF sin fecha de fin y no calentará para las duchas. "
            "Si quieres agua caliente, pásalo a auto."
        )

    if local_now.hour < evening_hour or blocked is None:
        return None
    start, end, tramo = blocked
    if (start - local_now).total_seconds() > horizon_hours * 3600:
        return None
    return (
        f"⚠️ Recordatorio: el termo está en modo OFF hasta el {until:%d/%m %H:%M} y no "
        f"calentará para {tramo} ({start:%H:%M}–{end:%H:%M}). Si necesitas agua caliente "
        "mañana, pásalo a auto."
    )
