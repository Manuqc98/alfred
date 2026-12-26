"""Lectura de solo lectura del estado del bot stocks200WMA (ADR-037), sin LLM ni red.

El bot del usuario calcula, para la cartera y su watchlist, la distancia de cada valor a su media
de 200 semanas (SMA200), el RSI y las señales de compra o venta, y lo guarda en una SQLite propia
(esquema v2: tablas `instantaneas`, `alertas` y `meta`). Alfred abre esa base de datos con
`mode=ro`, valida y sanea cada fila (los nombres vienen de Yahoo) y la muestra en Telegram, en la
herramienta `stocks200wma_status`, en el informe de los viernes y en `/mercados`. Solo datos y
condiciones, nunca recomendaciones.
"""

import json
import logging
import math
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from alfred.gateway.formatting import escape_html, spanish_number

logger = logging.getLogger("alfred.finance.stocks200wma")

SCHEMA_VERSION = 2
MAX_ROWS = 200
BUSY_TIMEOUT_MS = 2000
NAME_MAX_CHARS = 40
TOOL_MAX_CHARS = 3000
NEAREST_COUNT = 10
VIEWS = ("resumen", "senales", "cartera", "cerca")
SIGNAL_LABELS = {"BUY": "🟢 compra", "SELL": "🔴 venta"}

_SYMBOL = re.compile(r"[A-Z0-9.\-]{1,12}")
_MARKET = re.compile(r"[A-Z]{1,8}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}[T ][0-9:.+\-Z]{0,20}")
_NOT_NAME = re.compile(r"[^\w .,'()&/-]")

INCOMPATIBLE_SCHEMA = "la base de datos de stocks200WMA tiene un esquema no compatible"
UNAVAILABLE = "no se puede leer la base de datos de stocks200WMA"


class StocksDbError(Exception):
    """La base de datos no está configurada, no es válida o no se puede leer (mensaje legible)."""


@dataclass(frozen=True)
class Snapshot:
    simbolo: str
    mercado: str
    moneda: str
    nombre: str
    en_watchlist: bool
    en_cartera: bool
    precio: float
    sma200: Optional[float]
    distancia_pct: Optional[float]
    rsi14: Optional[float]
    actualizada_en: str


@dataclass(frozen=True)
class Signal:
    simbolo: str
    mercado: str
    senal: str
    moneda: str
    nombre: str
    precio: float
    sma200: Optional[float]
    rsi14: Optional[float]
    disparada_en: str

    @property
    def key(self) -> str:
        """Identificador estable de la señal para el vigilante: no lleva texto libre."""
        return f"{self.simbolo}|{self.mercado}|{self.senal}|{self.disparada_en}"


@dataclass(frozen=True)
class StocksStatus:
    snapshots: Tuple[Snapshot, ...] = ()
    signals: Tuple[Signal, ...] = ()
    vix: Optional[float] = None
    vix_at: str = ""
    yahoo_ok: Optional[bool] = None
    cartera_ok: Optional[bool] = None

    @property
    def last_cycle(self) -> str:
        moments = [s.actualizada_en for s in self.snapshots if s.actualizada_en]
        return max(moments) if moments else ""

    def portfolio(self) -> List[Snapshot]:
        return sorted((s for s in self.snapshots if s.en_cartera), key=lambda s: s.simbolo)

    def nearest(self, count: int = NEAREST_COUNT) -> List[Snapshot]:
        ranked = [s for s in self.snapshots if s.distancia_pct is not None]
        return sorted(ranked, key=lambda s: abs(s.distancia_pct or 0.0))[:count]


# ----------------------------------------------------------------------
# Lectura y saneado
# ----------------------------------------------------------------------


def clean_name(value: Any) -> str:
    """Nombre del valor apto para Telegram: sin símbolos raros, en una línea y corto."""
    name = " ".join(_NOT_NAME.sub(" ", str(value or "")).split())
    return name[:NAME_MAX_CHARS].strip()


def _code(value: Any, pattern: re.Pattern[str]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text if pattern.fullmatch(text) else None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _moment(value: Any) -> str:
    text = str(value or "").strip()
    return text if _MOMENT.fullmatch(text) else ""


def validate_db_path(raw: str) -> Path:
    """Ruta absoluta a un fichero regular que no sea un enlace simbólico."""
    text = (raw or "").strip()
    if not text:
        raise StocksDbError("STOCKS200WMA_DB_PATH no está configurada")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise StocksDbError("STOCKS200WMA_DB_PATH debe ser una ruta absoluta")
    try:
        info = path.lstat()
    except OSError:
        raise StocksDbError("no encuentro la base de datos de stocks200WMA") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise StocksDbError("la ruta de stocks200WMA no es un fichero normal")
    return path


def _snapshot(row: Mapping[str, Any]) -> Optional[Snapshot]:
    simbolo = _code(row["simbolo"], _SYMBOL)
    mercado = _code(row["mercado"], _MARKET)
    moneda = _code(row["moneda"], _CURRENCY)
    precio = _number(row["precio"])
    if not simbolo or not mercado or not moneda or precio is None:
        return None
    return Snapshot(
        simbolo=simbolo,
        mercado=mercado,
        moneda=moneda,
        nombre=clean_name(row["nombre"]),
        en_watchlist=bool(row["en_watchlist"]),
        en_cartera=bool(row["en_cartera"]),
        precio=precio,
        sma200=_number(row["sma200"]),
        distancia_pct=_number(row["distancia_pct"]),
        rsi14=_number(row["rsi14"]),
        actualizada_en=_moment(row["actualizada_en"]),
    )


def _signal(row: Mapping[str, Any]) -> Optional[Signal]:
    simbolo = _code(row["simbolo"], _SYMBOL)
    mercado = _code(row["mercado"], _MARKET)
    moneda = _code(row["moneda"], _CURRENCY)
    senal = str(row["senal"] or "").upper()
    precio = _number(row["precio"])
    disparada_en = _moment(row["disparada_en"])
    if not simbolo or not mercado or not moneda or senal not in SIGNAL_LABELS:
        return None
    if precio is None or not disparada_en:
        return None
    return Signal(
        simbolo=simbolo,
        mercado=mercado,
        senal=senal,
        moneda=moneda,
        nombre=clean_name(row["nombre"]),
        precio=precio,
        sma200=_number(row["sma200"]),
        rsi14=_number(row["rsi14"]),
        disparada_en=disparada_en,
    )


def _flag(value: Optional[str]) -> Optional[bool]:
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def read_status(path: Path) -> StocksStatus:
    """Lee el estado en solo lectura. Lanza `StocksDbError` con un motivo legible."""
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        raise StocksDbError(UNAVAILABLE) from None
    try:
        db.row_factory = sqlite3.Row
        db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise StocksDbError(INCOMPATIBLE_SCHEMA)
        snapshots = [
            snap
            for row in db.execute(
                "SELECT simbolo, mercado, moneda, nombre, en_watchlist, en_cartera, precio, "
                "sma200, distancia_pct, rsi14, actualizada_en FROM instantaneas "
                "ORDER BY en_cartera DESC, simbolo LIMIT ?",
                (MAX_ROWS,),
            )
            if (snap := _snapshot(row)) is not None
        ]
        signals = [
            sig
            for row in db.execute(
                "SELECT simbolo, mercado, senal, moneda, nombre, precio, sma200, rsi14, "
                "disparada_en FROM alertas ORDER BY disparada_en DESC, simbolo LIMIT ?",
                (MAX_ROWS,),
            )
            if (sig := _signal(row)) is not None
        ]
        meta = {
            str(row["clave"]): str(row["valor"])
            for row in db.execute(
                "SELECT clave, valor FROM meta WHERE clave IN ('vix_ultimo', 'yahoo_ok', "
                "'cartera_ok')"
            )
        }
    except sqlite3.Error:
        raise StocksDbError(INCOMPATIBLE_SCHEMA) from None
    finally:
        db.close()

    vix: Optional[float] = None
    vix_at = ""
    try:
        raw_vix = json.loads(meta.get("vix_ultimo") or "null")
    except ValueError:
        raw_vix = None
    if isinstance(raw_vix, Mapping):
        value = _number(raw_vix.get("valor"))
        vix = value if value is not None and 0 <= value < 1000 else None
        vix_at = _moment(raw_vix.get("actualizada_en")) if vix is not None else ""
    return StocksStatus(
        snapshots=tuple(snapshots),
        signals=tuple(signals),
        vix=vix,
        vix_at=vix_at,
        yahoo_ok=_flag(meta.get("yahoo_ok")),
        cartera_ok=_flag(meta.get("cartera_ok")),
    )


def is_configured(settings: Any) -> bool:
    return bool(str(getattr(settings, "stocks200wma_db_path", "") or "").strip())


def load_status(settings: Any) -> StocksStatus:
    """Valida la ruta de `.env` y lee el estado (síncrono: llamar con `asyncio.to_thread`)."""
    return read_status(validate_db_path(settings.stocks200wma_db_path))


# ----------------------------------------------------------------------
# Formato
# ----------------------------------------------------------------------


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "n/d"
    sign = "+" if value > 0 else ("−" if value < 0 else "")
    return f"{sign}{spanish_number(abs(value), 1)} %"


def _num(value: Optional[float], decimals: int = 2) -> str:
    return "n/d" if value is None else spanish_number(value, decimals)


def _day(moment: str) -> str:
    return moment[:10] if moment else "n/d"


def _health(status: StocksStatus) -> str:
    def label(flag: Optional[bool]) -> str:
        return "sí" if flag else ("no" if flag is False else "n/d")

    return f"Yahoo responde: {label(status.yahoo_ok)} · cartera al día: {label(status.cartera_ok)}"


def _snapshot_line(snap: Snapshot) -> str:
    name = f" ({snap.nombre})" if snap.nombre else ""
    return (
        f"- {snap.simbolo}.{snap.mercado}{name}: {_num(snap.precio)} {snap.moneda}, "
        f"a {_pct(snap.distancia_pct)} de la SMA200, RSI {_num(snap.rsi14, 0)}"
    )


def _signal_line(sig: Signal) -> str:
    name = f" ({sig.nombre})" if sig.nombre else ""
    label = "compra" if sig.senal == "BUY" else "venta"
    return (
        f"- Señal de {label} en {sig.simbolo}.{sig.mercado}{name} desde el "
        f"{_day(sig.disparada_en)}: precio {_num(sig.precio)} {sig.moneda}, "
        f"SMA200 {_num(sig.sma200)}, RSI {_num(sig.rsi14, 0)}"
    )


def format_tool_output(status: StocksStatus, simbolo: str = "", vista: str = "resumen") -> str:
    """Texto plano para el LLM (≤ 3.000 caracteres): solo datos y condiciones."""
    lines = [
        f"stocks200WMA · último ciclo: {_day(status.last_cycle)} · "
        f"VIX: {_num(status.vix)}" + (f" ({_day(status.vix_at)})" if status.vix_at else ""),
        _health(status),
    ]
    symbol = (simbolo or "").strip().upper()
    if symbol:
        if not _SYMBOL.fullmatch(symbol):
            return "Símbolo no válido: usa letras, números, punto o guion (hasta 12)."
        found = [s for s in status.snapshots if s.simbolo == symbol]
        sigs = [s for s in status.signals if s.simbolo == symbol]
        if not found and not sigs:
            return "\n".join(lines + [f"No hay datos de {symbol} en stocks200WMA."])
        lines += [_snapshot_line(s) for s in found]
        lines += [_signal_line(s) for s in sigs] or ["- Sin señales activas."]
    else:
        view = vista if vista in VIEWS else "resumen"
        if view in ("resumen", "senales"):
            lines.append(f"Señales activas ({len(status.signals)}):")
            lines += [_signal_line(s) for s in status.signals] or ["- Ninguna."]
        if view == "cartera":
            portfolio = status.portfolio()
            lines.append(f"Cartera ({len(portfolio)} valores):")
            lines += [_snapshot_line(s) for s in portfolio] or ["- Sin valores en cartera."]
        if view in ("resumen", "cerca"):
            lines.append(f"Los {NEAREST_COUNT} más cerca de su SMA200:")
            lines += [_snapshot_line(s) for s in status.nearest()] or ["- Sin datos."]
    text = "\n".join(lines)
    if len(text) > TOOL_MAX_CHARS:
        text = text[: TOOL_MAX_CHARS - 2].rsplit("\n", 1)[0] + "\n…"
    return text


def _html_row(snap: Snapshot, signals: Sequence[Signal]) -> str:
    active = [s for s in signals if s.simbolo == snap.simbolo and s.mercado == snap.mercado]
    mark = "".join(f" · {SIGNAL_LABELS[s.senal]}" for s in active)
    return (
        f"• <b>{escape_html(snap.simbolo)}</b>: {escape_html(_pct(snap.distancia_pct))} de la "
        f"SMA200 · RSI {escape_html(_num(snap.rsi14, 0))}{mark}"
    )


def format_portfolio_section(status: StocksStatus) -> Optional[str]:
    """Sección «📐 200 WMA de la cartera» para el informe de los viernes (HTML)."""
    portfolio = status.portfolio()
    if not portfolio:
        return None
    lines = ["📐 <b>200 WMA de la cartera</b>"]
    lines += [_html_row(snap, status.signals) for snap in portfolio[:40]]
    if status.vix is not None:
        lines.append(f"VIX: {escape_html(_num(status.vix))}")
    return "\n".join(lines)


def format_market_block(status: StocksStatus) -> str:
    """Bloque HTML de `/mercados`: señales activas, los más cercanos a la SMA200 y el VIX."""
    lines = [f"📐 <b>200 WMA</b> · último ciclo {escape_html(_day(status.last_cycle))}"]
    if status.vix is not None:
        lines.append(f"VIX: {escape_html(_num(status.vix))}")
    if status.yahoo_ok is False or status.cartera_ok is False:
        lines.append(f"⚠️ {escape_html(_health(status))}")
    for sig in status.signals[:10]:
        lines.append(
            f"• {SIGNAL_LABELS[sig.senal]} <b>{escape_html(sig.simbolo)}</b> "
            f"desde el {escape_html(_day(sig.disparada_en))}"
        )
    near = status.nearest(5)
    if near:
        lines.append("Más cerca de su SMA200:")
        lines += [_html_row(snap, status.signals) for snap in near]
    return "\n".join(lines)


def format_signal_alert(signals: Sequence[Signal], max_lines: int = 10) -> str:
    """Aviso del vigilante: hasta `max_lines` señales nuevas y «… y N más»."""
    lines = ["📐 <b>200 WMA · señales nuevas</b>"]
    for sig in signals[:max_lines]:
        name = f" ({escape_html(sig.nombre)})" if sig.nombre else ""
        lines.append(
            f"• {SIGNAL_LABELS[sig.senal]} <b>{escape_html(sig.simbolo)}</b>{name}: "
            f"{escape_html(_num(sig.precio))} {escape_html(sig.moneda)} · SMA200 "
            f"{escape_html(_num(sig.sma200))} · RSI {escape_html(_num(sig.rsi14, 0))}"
        )
    if len(signals) > max_lines:
        lines.append(f"… y {len(signals) - max_lines} más.")
    lines.append("<i>Solo datos de tu bot: no es una recomendación.</i>")
    return "\n".join(lines)
