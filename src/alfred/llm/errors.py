"""Clasificación de errores del proveedor LLM para mostrarlos sin volcar trazas al usuario."""

import re
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Las cuotas diarias de la API de Gemini se reinician a medianoche del Pacífico
QUOTA_RESET_TZ = ZoneInfo("America/Los_Angeles")


# El código HTTP va al principio del mensaje («503 UNAVAILABLE…») o en el cuerpo («'code': 503»)
_STATUS_CODE_RE = re.compile(r"""^\s*([1-5]\d{2})\b|["']code["']:\s*([1-5]\d{2})\b""")


def error_status_code(error: BaseException) -> Optional[int]:
    """Código HTTP del error del proveedor, o None; nunca un número suelto del mensaje."""
    code = getattr(error, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    match = _STATUS_CODE_RE.search(str(error))
    if not match:
        return None
    return int(match.group(1) or match.group(2))


def is_daily_quota_error(error_text: str) -> bool:
    """429 por cuota diaria agotada (no por ráfaga de peticiones por minuto)."""
    return "RESOURCE_EXHAUSTED" in error_text and "PerDay" in error_text


def is_billing_error(error_text: str) -> bool:
    """402: saldo prepagado agotado o cuenta de facturación suspendida.

    No es transitorio ni depende del modelo: todos comparten la cuenta de facturación.
    """
    return (
        error_text.startswith("402 ")
        or "'code': 402" in error_text
        or "prepayment credits" in error_text.lower()
    )


def next_quota_reset(tz: ZoneInfo, now: Optional[datetime] = None) -> datetime:
    """Próximo reinicio de la cuota diaria de Gemini expresado en la zona `tz`."""
    now_pt = (now or datetime.now(timezone.utc)).astimezone(QUOTA_RESET_TZ)
    reset = datetime.combine(now_pt.date() + timedelta(days=1), time.min, tzinfo=QUOTA_RESET_TZ)
    return reset.astimezone(tz)


def describe_llm_error(
    error: Exception, tz: ZoneInfo, now: Optional[datetime] = None
) -> Optional[str]:
    """Mensaje legible para errores conocidos del LLM; None si no es un error del proveedor."""
    text = str(error)
    if is_billing_error(text):
        return (
            "💳 La API de Gemini se ha quedado sin saldo prepagado, así que no puedo razonar. "
            "Recárgalo en AI Studio → Billing (mínimo 5 $): con saldo activo se gastan primero "
            "los créditos de Google AI Pro. Los recordatorios y la captura con «+» siguen "
            "funcionando."
        )
    if is_daily_quota_error(text):
        current = (now or datetime.now(timezone.utc)).astimezone(tz)
        reset = next_quota_reset(tz, current)
        day = "hoy" if reset.date() == current.date() else "mañana"
        return (
            "⏳ Se ha agotado la cuota diaria de Gemini en todos los modelos disponibles. "
            f"Se renueva {day} a las {reset:%H:%M}; hasta entonces no puedo razonar, aunque los "
            "recordatorios y la captura con «+» siguen funcionando."
        )
    if "RESOURCE_EXHAUSTED" in text:
        return (
            "⏳ Gemini está limitando las peticiones por minuto. Inténtelo de nuevo en un minuto."
        )
    status = error_status_code(error)
    if (
        isinstance(error, TimeoutError)
        or "timed out" in text.lower()
        or "timeout" in type(error).__name__.lower()
        or "DEADLINE_EXCEEDED" in text
        or status == 504
    ):
        return "⏱️ Gemini ha tardado demasiado en responder. Inténtelo de nuevo en un momento."
    if (
        "UNAVAILABLE" in text
        or "overloaded" in text
        or "INTERNAL" in text
        or type(error).__name__ == "ServerError"
        or status in (500, 502, 503)
    ):
        return "🌩️ Los servidores de Gemini están saturados o devolviendo un error temporal. Inténtelo de nuevo en unos minutos."
    return None
