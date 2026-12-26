"""Cierre de jornada de la SM1 (ADR-038): resultado de las apuestas del pase y de las reales.

Los lunes, Alfred lanza `<SM1_BOT_DIR>/.venv/bin/python main.py --cierre-jornada` con el mismo
entorno mínimo y los mismos límites que el pase del sábado (`sm1_pass.run_bot`), valida en código
su único JSON (contrato v1, compartido con el bot) y lo formatea en HTML sin LLM. Si no hay
apuestas liquidadas ni pendientes, no dice nada; una huella en `kv_state` evita repetir el mismo
cierre. En el log solo quedan el tipo de error o el código de salida, nunca la salida del bot.
"""

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from alfred.config import Settings
from alfred.gateway.formatting import escape_html, spanish_number
from alfred.proactivity.sm1_pass import (
    BOOKMAKER_LABELS,
    MAX_STDOUT_BYTES,
    PASS_TIMEOUT_SECONDS,
    _text,
    run_bot,
)

logger = logging.getLogger("alfred.proactivity.sm1_close")

CLOSE_VERSION = 1
CLOSE_FLAG = "--cierre-jornada"
SM1_CLOSE_STATE_KEY = "sm1_close_sent"
MAX_DETAIL = 40
MAX_DETAIL_SHOWN = 25
MAX_WARNINGS = 20
MAX_WARNINGS_SHOWN = 8
MAX_FINGERPRINTS = 12
MAX_COUNT = 10_000
MAX_EUROS = 1_000_000.0
MAX_ODDS = 100_000.0
ORIGINS = ("pase", "real")


@dataclass(frozen=True)
class Summary:
    """Bloque `{apuestas, aciertos, pendientes, apostado_eur, beneficio_eur, roi_pct, clv}`."""

    apuestas: int
    aciertos: int
    pendientes: int
    apostado: float
    beneficio: float
    roi: Optional[float]
    clv: Optional[float]


@dataclass(frozen=True)
class Pair:
    pase: Optional[Summary]
    reales: Optional[Summary]


@dataclass(frozen=True)
class Detail:
    origen: str
    partido: str
    seleccion: str
    casa: str
    cuota: float
    cuota_cierre: Optional[float]
    clv: Optional[float]
    acierto: Optional[bool]
    beneficio: Optional[float]


@dataclass(frozen=True)
class CloseReport:
    temporada: str
    jornada: int
    completa: bool
    jornada_resumen: Pair
    temporada_resumen: Pair
    detalle: Tuple[Detail, ...]
    avisos: Tuple[str, ...]


@dataclass(frozen=True)
class CloseResult:
    report: Optional[CloseReport]
    error: str = ""


class _Invalid(ValueError):
    """Un valor del contrato está fuera de rango: se descarta toda la salida."""


def is_enabled(settings: Settings) -> bool:
    return bool(settings.sm1_close_enabled and settings.sm1_bot_dir.strip())


# ----------------------------------------------------------------------
# Validación del contrato v1 (estricta: un valor fuera de rango invalida todo)
# ----------------------------------------------------------------------


def _num(value: Any, low: float, high: float, *, nullable: bool = False) -> Optional[float]:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Invalid
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise _Invalid
    return number


def _req(value: Any, low: float, high: float) -> float:
    number = _num(value, low, high)
    if number is None:
        raise _Invalid
    return number


def _int(value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _Invalid
    return value


def _summary(raw: Any) -> Optional[Summary]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise _Invalid
    apuestas = _int(raw.get("apuestas"), 0, MAX_COUNT)
    aciertos = _int(raw.get("aciertos"), 0, apuestas)
    pendientes = _int(raw.get("pendientes"), 0, MAX_COUNT)
    apostado = _req(raw.get("apostado_eur"), 0, MAX_EUROS)
    beneficio = _req(raw.get("beneficio_eur"), -MAX_EUROS, MAX_EUROS)
    roi = _num(raw.get("roi_pct"), -100, 100_000, nullable=True)
    clv = _num(raw.get("clv_medio_pct"), -100, 100_000, nullable=True)
    return Summary(apuestas, aciertos, pendientes, apostado, beneficio, roi, clv)


def _pair(raw: Any) -> Pair:
    if not isinstance(raw, Mapping):
        raise _Invalid
    return Pair(_summary(raw.get("pase")), _summary(raw.get("reales")))


def _detail(raw: Any) -> Detail:
    if not isinstance(raw, Mapping) or raw.get("origen") not in ORIGINS:
        raise _Invalid
    acierto = raw.get("acierto")
    if acierto is not None and not isinstance(acierto, bool):
        raise _Invalid
    partido = _text(raw.get("partido"), 80)
    if not partido:
        raise _Invalid
    cuota = _req(raw.get("cuota"), 0, MAX_ODDS)
    return Detail(
        origen=str(raw["origen"]),
        partido=partido,
        seleccion=_text(raw.get("seleccion"), 60),
        casa=_text(raw.get("casa"), 30),
        cuota=cuota,
        cuota_cierre=_num(raw.get("cuota_cierre"), 1, MAX_ODDS, nullable=True),
        clv=_num(raw.get("clv_pct"), -100, 100_000, nullable=True),
        acierto=acierto,
        beneficio=_num(raw.get("beneficio_eur"), -MAX_EUROS, MAX_EUROS, nullable=True),
    )


def validate_close(data: Any) -> Optional[CloseReport]:
    """Contrato v1 del cierre de jornada, o None si no lo cumple."""
    if not isinstance(data, Mapping) or data.get("version") != CLOSE_VERSION:
        return None
    try:
        temporada = _text(data.get("temporada"), 20)
        jornada = _int(data.get("jornada"), 1, 200)
        if not temporada or not _text(data.get("generado"), 40):
            raise _Invalid
        completa = data.get("completa")
        if not isinstance(completa, bool):
            raise _Invalid
        raw_detail, raw_warnings = data.get("detalle"), data.get("avisos")
        if not isinstance(raw_detail, list) or len(raw_detail) > MAX_DETAIL:
            raise _Invalid
        if not isinstance(raw_warnings, list) or len(raw_warnings) > MAX_WARNINGS:
            raise _Invalid
        return CloseReport(
            temporada=temporada,
            jornada=jornada,
            completa=completa,
            jornada_resumen=_pair(data.get("jornada_resumen")),
            temporada_resumen=_pair(data.get("temporada_resumen")),
            detalle=tuple(_detail(item) for item in raw_detail),
            avisos=tuple(w for w in (_text(item, 200) for item in raw_warnings) if w),
        )
    except _Invalid:
        return None


def _load_json(stdout: bytes) -> Any:
    """Un único JSON en la salida estándar (o en su última línea que empiece por `{`)."""
    if len(stdout) > MAX_STDOUT_BYTES:
        return None
    try:
        text = stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    for candidate in [text] + [ln for ln in reversed(text.splitlines()) if ln.startswith("{")]:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def parse_close_output(stdout: bytes) -> Optional[CloseReport]:
    return validate_close(_load_json(stdout))


def bot_error(stdout: bytes) -> str:
    """Motivo `{"version": 1, "error": "…"}` que deja el bot al fallar (texto corto y limpio)."""
    data = _load_json(stdout)
    if isinstance(data, Mapping) and data.get("version") == CLOSE_VERSION:
        return _text(data.get("error"), 160)
    return ""


def has_bets(report: CloseReport) -> bool:
    """Hay algo que contar: apuestas liquidadas o pendientes de la jornada."""
    blocks = (report.jornada_resumen.pase, report.jornada_resumen.reales)
    return bool(report.detalle) or any(b and (b.apuestas or b.pendientes) for b in blocks)


def close_fingerprint(report: CloseReport) -> str:
    """Huella estable de la jornada y sus resultados: cambia si se liquida algo pendiente."""
    payload = {
        "temporada": report.temporada,
        "jornada": report.jornada,
        "resumen": [
            None if b is None else [b.apuestas, b.aciertos, b.pendientes, round(b.beneficio, 2)]
            for b in (report.jornada_resumen.pase, report.jornada_resumen.reales)
        ],
        "detalle": [
            [d.origen, d.partido, d.seleccion, d.acierto, d.beneficio] for d in report.detalle
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def load_fingerprints(raw: Optional[str]) -> List[str]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(item) for item in data if isinstance(item, str)] if isinstance(data, list) else []


def remember_fingerprint(raw: Optional[str], fingerprint: str) -> str:
    kept = [item for item in load_fingerprints(raw) if item != fingerprint]
    return json.dumps((kept + [fingerprint])[-MAX_FINGERPRINTS:])


# ----------------------------------------------------------------------
# Formato (HTML de Telegram, sin LLM)
# ----------------------------------------------------------------------


def _signed_euros(value: float) -> str:
    sign = "+" if value > 0 else "−" if value < 0 else ""
    return f"{sign}{spanish_number(abs(value), 2)} €"


def _signed_pct(value: float) -> str:
    sign = "+" if value > 0 else "−" if value < 0 else ""
    return f"{sign}{spanish_number(abs(value), 1)} %"


def _summary_line(label: str, block: Optional[Summary]) -> Optional[str]:
    if block is None or not (block.apuestas or block.pendientes):
        return None
    parts = [f"{block.apuestas} liquidada(s), {block.aciertos} acierto(s)"]
    if block.pendientes:
        parts.append(f"{block.pendientes} pendiente(s)")
    parts.append(f"{spanish_number(block.apostado, 2)} € apostados")
    if block.apuestas:
        parts.append(_signed_euros(block.beneficio))
    if block.roi is not None:
        parts.append(f"ROI {_signed_pct(block.roi)}")
    if block.clv is not None:
        parts.append(f"CLV medio {_signed_pct(block.clv)}")
    return f"{label}: " + " · ".join(parts)


def _summary_lines(pair: Pair) -> List[str]:
    lines = [
        _summary_line("📋 <b>Pase del sábado</b>", pair.pase),
        _summary_line("💶 <b>Tus apuestas</b>", pair.reales),
    ]
    return [line for line in lines if line]


def _detail_line(item: Detail) -> str:
    icon = "⏳" if item.acierto is None else "✅" if item.acierto else "❌"
    title = f"{escape_html(item.seleccion)} — " if item.seleccion else ""
    line = f"{icon} {title}{escape_html(item.partido)}"
    if item.cuota >= 1:
        house = BOOKMAKER_LABELS.get(item.casa.lower(), item.casa)
        line += f" · {spanish_number(item.cuota, 2)}" + (
            f" en {escape_html(house)}" if house else ""
        )
    closing = []
    if item.cuota_cierre is not None:
        closing.append(f"cierre {spanish_number(item.cuota_cierre, 2)}")
    if item.clv is not None:
        closing.append(f"CLV {_signed_pct(item.clv)}")
    if closing:
        line += f" ({', '.join(closing)})"
    if item.beneficio is not None and item.acierto is not None:
        line += f" · {_signed_euros(item.beneficio)}"
    return line


def _detail_section(title: str, items: Sequence[Detail]) -> List[str]:
    if not items:
        return []
    return [title] + [_detail_line(item) for item in items]


def format_close(report: CloseReport) -> str:
    lines = [
        f"🏐 <b>SM1 · Cierre de la jornada {report.jornada}</b> "
        f"(temporada {escape_html(report.temporada)})"
    ]
    if not report.completa:
        lines.append("⏳ <i>La jornada aún no ha terminado del todo.</i>")
    lines += _summary_lines(report.jornada_resumen)
    shown = report.detalle[:MAX_DETAIL_SHOWN]
    lines += _detail_section(
        "<b>Pase del sábado</b>", [d for d in shown if d.origen == "pase"]
    ) + _detail_section("<b>Tus apuestas</b>", [d for d in shown if d.origen == "real"])
    if len(report.detalle) > MAX_DETAIL_SHOWN:
        lines.append(f"… y {len(report.detalle) - MAX_DETAIL_SHOWN} apuestas más.")
    season = _summary_lines(report.temporada_resumen)
    if season:
        lines.append("📈 <b>En la temporada</b>")
        lines += season
    lines += [f"⚠️ {escape_html(w)}" for w in report.avisos[:MAX_WARNINGS_SHOWN]]
    if len(report.avisos) > MAX_WARNINGS_SHOWN:
        lines.append(f"⚠️ … y {len(report.avisos) - MAX_WARNINGS_SHOWN} avisos más.")
    lines.append("<i>Lo calcula tu bot con los resultados y las cuotas de cierre.</i>")
    return "\n".join(lines)


def format_failure(reason: str) -> str:
    return (
        "🏐 <b>SM1 · Cierre de la jornada</b>\n"
        f"⚠️ No he podido calcular el cierre: {escape_html(reason)}."
    )


# ----------------------------------------------------------------------
# Ejecución
# ----------------------------------------------------------------------


async def run_close(settings: Settings, timeout: float = PASS_TIMEOUT_SECONDS) -> CloseResult:
    """Ejecuta el cierre de jornada y devuelve el informe validado o el motivo del fallo."""
    run = await run_bot(settings, CLOSE_FLAG, timeout, "el cierre de jornada")
    if run.stdout is None:
        reason = bot_error(run.failed_output) if run.failed_output else ""
        return CloseResult(None, reason or run.error)
    report = parse_close_output(run.stdout)
    if report is None:
        logger.warning("SM1: la salida del cierre de jornada no cumple el contrato v1.")
        return CloseResult(None, "la salida del bot no es válida")
    logger.info("SM1: cierre de la jornada con %d apuestas en el detalle.", len(report.detalle))
    return CloseResult(report)
