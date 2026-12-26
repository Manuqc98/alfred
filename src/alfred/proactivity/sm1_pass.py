"""Pase del sábado de la SM1 (ADR-032): ejecuta el bot de apuestas del usuario y formatea su salida.

Cuando el vigilante de cuotas guarda una instantánea (una casa ha publicado la jornada), Alfred
lanza `<SM1_BOT_DIR>/.venv/bin/python main.py --pase-sabado` con un entorno mínimo (nada del `.env`
de Alfred), lee de su salida estándar un único JSON (contrato v1), lo valida en código y lo
formatea en HTML sin LLM. Alfred solo muestra lo que calcula el bot: nunca apuesta, ni deposita,
ni entra en ninguna casa. En el log solo quedan el tipo de error o el código de salida, nunca la
salida del bot.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import signal
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from alfred.config import Settings
from alfred.gateway.formatting import WEEKDAYS_SHORT, escape_html, spanish_number

logger = logging.getLogger("alfred.proactivity.sm1_pass")

PASS_VERSION = 1
PASS_TIMEOUT_SECONDS = 180
MAX_STDOUT_BYTES = 256 * 1024
READ_CHUNK_BYTES = 64 * 1024
MAX_BETS = 30
MAX_LEGS = 6
MAX_DISCARDS_SHOWN = 8
MAX_WARNINGS = 10
ENV_PASSTHROUGH = ("PATH", "HOME", "LANG", "TZ")
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
BOOKMAKER_LABELS = {"winamax.es": "Winamax", "1xbet": "1xBet"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class Bet:
    partido: str
    inicio: str
    seleccion: str
    casa: str
    cuota: float
    prob: float
    ev: float
    stake: float
    motivo: str


@dataclass(frozen=True)
class Leg:
    partido: str
    seleccion: str
    cuota: Optional[float]


@dataclass(frozen=True)
class Combo:
    patas: Tuple[Leg, ...]
    cuota: float
    prob: float
    ev: float
    stake: float


@dataclass(frozen=True)
class PassReport:
    """Salida del bot ya validada y limpia."""

    jornada: str
    apuestas: Tuple[Bet, ...]
    combinada: Optional[Combo]
    descartes: Tuple[Tuple[str, str], ...]
    avisos: Tuple[str, ...]


@dataclass(frozen=True)
class PassResult:
    report: Optional[PassReport]
    error: str = ""  # Motivo corto para el usuario si no hay informe


def is_enabled(settings: Settings) -> bool:
    """Hace falta el bot y la carpeta de instantáneas que lee."""
    return bool(settings.sm1_bot_dir.strip() and settings.sm1_prematch_dir.strip())


# ----------------------------------------------------------------------
# Validación del contrato v1
# ----------------------------------------------------------------------


def _text(value: Any, max_chars: int) -> str:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    text = " ".join(_CONTROL.sub(" ", str(value)).split())
    return text[:max_chars].strip()


def _number(value: Any, low: float, high: float) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and low <= number <= high else None


def _bet(raw: Any) -> Optional[Bet]:
    if not isinstance(raw, Mapping):
        return None
    partido, seleccion = _text(raw.get("partido"), 80), _text(raw.get("seleccion"), 60)
    cuota = _number(raw.get("cuota"), 1.0001, 1000)
    prob = _number(raw.get("prob"), 0, 1)
    ev = _number(raw.get("ev"), -1, 100)
    stake = _number(raw.get("stake_eur"), 0, 10000)
    if not partido or not seleccion:
        return None
    if cuota is None or prob is None or ev is None or stake is None:
        return None
    return Bet(
        partido,
        _text(raw.get("inicio"), 40),
        seleccion,
        _text(raw.get("casa"), 30),
        cuota,
        prob,
        ev,
        stake,
        _text(raw.get("motivo"), 200),
    )


def _leg(raw: Any) -> Optional[Leg]:
    if isinstance(raw, str):
        text = _text(raw, 120)
        return Leg(text, "", None) if text else None
    if not isinstance(raw, Mapping):
        return None
    partido, seleccion = _text(raw.get("partido"), 80), _text(raw.get("seleccion"), 60)
    if not partido and not seleccion:
        return None
    return Leg(partido, seleccion, _number(raw.get("cuota"), 1.0001, 1000))


def _combo(raw: Any) -> Tuple[bool, Optional[Combo]]:
    """(válida, combinada). `null` es válido y significa «sin combinada»."""
    if raw is None:
        return True, None
    if not isinstance(raw, Mapping) or not isinstance(raw.get("patas"), list):
        return False, None
    legs = [_leg(item) for item in raw["patas"]]
    cuota = _number(raw.get("cuota"), 1.0001, 100000)
    prob = _number(raw.get("prob"), 0, 1)
    ev = _number(raw.get("ev"), -1, 1000)
    stake = _number(raw.get("stake_eur"), 0, 10000)
    if not 2 <= len(legs) <= MAX_LEGS or any(leg is None for leg in legs):
        return False, None
    if cuota is None or prob is None or ev is None or stake is None:
        return False, None
    return True, Combo(tuple(leg for leg in legs if leg), cuota, prob, ev, stake)


def validate_report(data: Any) -> Optional[PassReport]:
    """Contrato v1 estricto en apuestas y combinada; descartes y avisos, solo los válidos."""
    if not isinstance(data, Mapping) or data.get("version") != PASS_VERSION:
        return None
    jornada = _text(data.get("jornada"), 10)
    raw_bets = data.get("apuestas")
    if not jornada or not isinstance(raw_bets, list) or len(raw_bets) > MAX_BETS:
        return None
    bets = [_bet(item) for item in raw_bets]
    if any(bet is None for bet in bets):
        return None
    valid, combo = _combo(data.get("combinada"))
    if not valid:
        return None
    raw_discards = data.get("descartes")
    discards: List[Tuple[str, str]] = []
    for item in raw_discards if isinstance(raw_discards, list) else []:
        if isinstance(item, Mapping):
            partido = _text(item.get("partido"), 80)
            if partido:
                discards.append((partido, _text(item.get("motivo"), 160)))
    raw_warnings = data.get("avisos")
    warnings = [
        w
        for w in (
            _text(item, 300) for item in (raw_warnings if isinstance(raw_warnings, list) else [])
        )
        if w
    ]
    return PassReport(
        jornada,
        tuple(bet for bet in bets if bet),
        combo,
        tuple(discards),
        tuple(warnings[:MAX_WARNINGS]),
    )


def parse_pass_output(stdout: bytes) -> Optional[PassReport]:
    """Un único JSON en la salida estándar (o, si el bot escribe algo antes, en la última línea)."""
    if len(stdout) > MAX_STDOUT_BYTES:
        return None
    try:
        text = stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    candidates = [text] + [line for line in reversed(text.splitlines()) if line.startswith("{")]
    for candidate in candidates:
        try:
            return validate_report(json.loads(candidate))
        except ValueError:
            continue
    return None


def report_signature(report: PassReport) -> str:
    """Huella de lo que se apuesta (partido, selección, casa, cuota y stake) para no repetir."""
    payload = {
        "apuestas": [
            [bet.partido, bet.seleccion, bet.casa, round(bet.cuota, 3), round(bet.stake, 2)]
            for bet in report.apuestas
        ],
        "combinada": None
        if report.combinada is None
        else [
            [[leg.partido, leg.seleccion] for leg in report.combinada.patas],
            round(report.combinada.cuota, 3),
            round(report.combinada.stake, 2),
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


# ----------------------------------------------------------------------
# Formato (HTML de Telegram, sin LLM)
# ----------------------------------------------------------------------


def _pct(value: float, signed: bool = False) -> str:
    sign = ("+" if value > 0 else "−" if value < 0 else "") if signed else ""
    return f"{sign}{spanish_number(abs(value) * 100, 1)} %"


def _euros(value: float) -> str:
    decimals = 0 if float(value).is_integer() else 2
    return f"{spanish_number(value, decimals)} €"


def _moment(raw: str, tz: ZoneInfo) -> str:
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        return ""
    local = moment.astimezone(tz)
    return f"{WEEKDAYS_SHORT[local.weekday()]} {local:%H:%M}"


def _house(slug: str) -> str:
    return BOOKMAKER_LABELS.get(slug.lower(), slug)


def format_pass(report: PassReport, tz: ZoneInfo) -> str:
    lines = [f"🏐 <b>SM1 · Pase del sábado</b> (jornada {escape_html(report.jornada)})"]
    if report.apuestas:
        total = sum(bet.stake for bet in report.apuestas)
        lines.append(f"💶 <b>Apuestas</b> ({len(report.apuestas)}, {_euros(total)} en total):")
        for bet in report.apuestas:
            when = _moment(bet.inicio, tz)
            title = f"• <b>{escape_html(bet.seleccion)}</b> — {escape_html(bet.partido)}"
            lines.append(title + (f" · {when}" if when else ""))
            where = f" en {escape_html(_house(bet.casa))}" if bet.casa else ""
            lines.append(
                f"   {spanish_number(bet.cuota, 2)}{where} · prob {_pct(bet.prob)} · "
                f"EV {_pct(bet.ev, signed=True)} · {_euros(bet.stake)}"
            )
            if bet.motivo:
                lines.append(f"   <i>{escape_html(bet.motivo)}</i>")
    else:
        lines.append("💶 Sin apuestas: ningún partido pasa los filtros del bot.")
    combo = report.combinada
    if combo:
        legs = " + ".join(
            escape_html(" ".join(part for part in (leg.seleccion, f"({leg.partido})") if part))
            if leg.seleccion
            else escape_html(leg.partido)
            for leg in combo.patas
        )
        lines.append(
            f"🔗 <b>Combinada</b>: {legs} · {spanish_number(combo.cuota, 2)} · "
            f"prob {_pct(combo.prob)} · EV {_pct(combo.ev, signed=True)} · {_euros(combo.stake)}"
        )
    if report.descartes:
        lines.append(f"🚫 Descartes ({len(report.descartes)}):")
        for partido, motivo in report.descartes[:MAX_DISCARDS_SHOWN]:
            lines.append(
                f"• {escape_html(partido)}" + (f": {escape_html(motivo)}" if motivo else "")
            )
        if len(report.descartes) > MAX_DISCARDS_SHOWN:
            lines.append(f"• … y {len(report.descartes) - MAX_DISCARDS_SHOWN} más")
    lines += [f"⚠️ {escape_html(warning)}" for warning in report.avisos]
    lines.append(
        "<i>Lo calcula tu bot con las cuotas guardadas. Alfred no apuesta: decides tú.</i>"
    )
    return "\n".join(lines)


def format_failure(reason: str) -> str:
    return (
        "🏐 <b>SM1 · Pase del sábado</b>\n"
        f"⚠️ No he podido calcular las apuestas: {escape_html(reason)}."
    )


# ----------------------------------------------------------------------
# Ejecución
# ----------------------------------------------------------------------


def subprocess_env(
    settings: Settings, environ: Optional[Mapping[str, str]] = None
) -> Dict[str, str]:
    """Entorno mínimo: PATH, HOME, LANG, TZ y la carpeta de instantáneas. Nada del `.env`."""
    source = os.environ if environ is None else environ
    env = {key: source[key] for key in ENV_PASSTHROUGH if source.get(key)}
    env.setdefault("PATH", DEFAULT_PATH)
    env.setdefault("TZ", settings.timezone)
    if settings.sm1_prematch_dir.strip():
        env["SM1_PREMATCH_DIR"] = str(Path(settings.sm1_prematch_dir).expanduser())
    return env


PASS_FLAG = "--pase-sabado"


def bot_command(settings: Settings, flag: str = PASS_FLAG) -> Tuple[Path, Sequence[str]]:
    """(carpeta del bot, argv) del modo pedido (`--pase-sabado`, `--cierre-jornada`)."""
    bot_dir = Path(settings.sm1_bot_dir).expanduser()
    return bot_dir, (str(bot_dir / ".venv" / "bin" / "python"), "main.py", flag)


@dataclass(frozen=True)
class BotRun:
    """Salida estándar del bot (si terminó bien) o el motivo corto del fallo."""

    stdout: Optional[bytes]
    error: str = ""
    # Salida de un bot que terminó con código distinto de 0 (su `{"version", "error"}`)
    failed_output: bytes = b""


async def _read_capped(process: asyncio.subprocess.Process) -> bytes:
    """Lee la salida estándar hasta EOF o hasta pasar el tope, y espera al proceso si cabe.

    Si la salida supera `MAX_STDOUT_BYTES` se deja de leer (el proceso sigue vivo y lo mata el
    `finally` de `run_bot`): un bot desbocado no puede llenar la memoria de Alfred.
    """
    if process.stdout is None:
        return b""
    chunks: List[bytes] = []
    total = 0
    while total <= MAX_STDOUT_BYTES:
        chunk = await process.stdout.read(READ_CHUNK_BYTES)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total <= MAX_STDOUT_BYTES:
        await process.wait()
    return b"".join(chunks)


def _kill_group(process: asyncio.subprocess.Process) -> None:
    """Mata el grupo entero del bot (él y lo que haya lanzado): corre en su propia sesión."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


async def run_bot(
    settings: Settings, flag: str, timeout: float = PASS_TIMEOUT_SECONDS, label: str = "el bot"
) -> BotRun:
    """Ejecuta `main.py <flag>` del bot de apuestas y devuelve su salida estándar o el fallo.

    El bot corre en su propia sesión (`start_new_session`): si se pasa de tiempo, de salida o
    se cancela la tarea, el `finally` mata a todo su grupo de procesos y lo espera. En el log
    solo queda `label`, el tipo de error o el código de salida, nunca la salida.
    """
    bot_dir, argv = bot_command(settings, flag)
    if not (bot_dir / "main.py").is_file() or not Path(argv[0]).exists():
        logger.warning("SM1: no encuentro el bot de apuestas para %s.", label)
        return BotRun(None, "no encuentro el bot de apuestas (SM1_BOT_DIR)")
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(bot_dir),
            env=subprocess_env(settings),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as err:
        logger.warning("SM1: no se pudo lanzar %s (%s).", label, type(err).__name__)
        return BotRun(None, "no se pudo lanzar el bot")
    finished = False
    try:
        try:
            stdout = await asyncio.wait_for(_read_capped(process), timeout)
        except asyncio.TimeoutError:
            logger.warning("SM1: %s superó %d s y se ha parado.", label, int(timeout))
            return BotRun(None, f"el bot tardó más de {int(timeout)} s")
        finished = len(stdout) <= MAX_STDOUT_BYTES
    finally:
        # Tiempo agotado, salida excesiva o tarea cancelada: fuera el bot y lo que haya lanzado
        if not finished:
            _kill_group(process)
        if process.returncode is None:
            await process.wait()
    if len(stdout) > MAX_STDOUT_BYTES:
        logger.warning("SM1: la salida de %s supera el tope y se ha parado.", label)
        return BotRun(None, "la salida del bot es demasiado grande")
    if process.returncode != 0:
        logger.warning("SM1: %s terminó con el código %s.", label, process.returncode)
        return BotRun(
            None, f"el bot terminó con el código {process.returncode}", failed_output=stdout
        )
    return BotRun(stdout)


async def run_pass(settings: Settings, timeout: float = PASS_TIMEOUT_SECONDS) -> PassResult:
    """Ejecuta el pase del sábado y devuelve el informe validado o el motivo del fallo."""
    run = await run_bot(settings, PASS_FLAG, timeout, "el pase del sábado")
    if run.stdout is None:
        return PassResult(None, run.error)
    report = parse_pass_output(run.stdout)
    if report is None:
        logger.warning("SM1: la salida del pase del sábado no cumple el contrato v1.")
        return PassResult(None, "la salida del bot no es válida")
    logger.info("SM1: pase del sábado con %d apuestas.", len(report.apuestas))
    return PassResult(report)
