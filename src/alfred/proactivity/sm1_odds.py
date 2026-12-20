"""Vigilante de cuotas de la SM1 (Superliga Masculina de voleibol): avisa cuando salen (ADR-021).

Sin LLM ni navegador. El calendario sale del API público de la RFEVB (el mismo que usa el informe
SM1 de los viernes) y las cuotas, de OddsPapi (plan gratuito con clave): Winamax y 1xBet no se
dejan leer sin saltarse su protección anti-bots. Alfred solo avisa: nunca apuesta, ni entra en
ninguna casa, ni maneja sus credenciales.

Pase del sábado (ADR-032): con `SM1_PREMATCH_DIR`, cada vez que una casa publica la jornada se
guarda una instantánea JSON de sus cuotas para que el bot de apuestas del usuario las use.
"""

import asyncio
import contextlib
import html
import json
import logging
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from alfred.config import Settings
from alfred.gateway.formatting import WEEKDAYS_SHORT, escape_html, spanish_number

logger = logging.getLogger("alfred.proactivity.sm1_odds")

RFEVB_API_URL = "https://rfevb.fontventa.com/api/competiciones"
ODDSPAPI_URL = "https://api.oddspapi.io/v4"
HTTP_TIMEOUT_SECONDS = 15
# Los horarios de la RFEVB son peninsulares; los partidos de Canarias llevan además la hora local
RFEVB_TZ = ZoneInfo("Europe/Madrid")
# Partidos que no cuentan para la ventana de la jornada
SKIPPED_MATCH_FLAGS = ("finalizado", "esAplazado", "esSuspendido", "esFueraFechaJornada")

# Mercado «Winner» (1-2) del voleibol en OddsPapi y sus dos resultados
WINNER_MARKET_ID = "231"
WINNER_OUTCOME_IDS = ("231", "232")
# OddsPapi exige una pausa (~1 s) entre dos peticiones seguidas al mismo endpoint
ODDSPAPI_COOLDOWN_SECONDS = 1.5
# Partidos de OddsPapi que cuentan como de la jornada: margen alrededor de los de la RFEVB
FIXTURE_MARGIN = timedelta(hours=12)

BOOKMAKER_NAMES = {"winamax.es": "Winamax", "1xbet": "1xBet"}
# Dominios a los que puede apuntar el enlace de un partido que da OddsPapi: otro dominio (una
# web que imita a la casa) se queda sin enlace
LINK_DOMAINS = ("winamax.es", "1xbet.es", "1xbet.com")
# Los nombres de los equipos vienen de internet y acaban en la conversación: solo caracteres
# de nombre y como mucho esta longitud
NAME_MAX_CHARS = 40
# Enlace del final del aviso; SM1_ODDS_LINKS lo cambia (p. ej., a la página de la SM1)
BOOKMAKER_LINKS = {
    "winamax.es": "https://www.winamax.es/apuestas-deportivas",
    "1xbet": "https://1xbet.es/",
}

# El job se despierta cada 5 minutos, pero solo consulta OddsPapi cuando toca
TICK_MINUTES = 5
# Margen para que un despertar de unos segundos antes no se salte una revisión
CHECK_SLACK = timedelta(minutes=2)
# Cada cuánto se vuelve a leer el calendario de la RFEVB
SCHEDULE_TTL = timedelta(hours=3)
# La temporada de la SM1 empieza en otoño: de julio en adelante cuenta como la siguiente
SEASON_START_MONTH = 7

_PENINSULA_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*en la pen", re.IGNORECASE)
_TIME = re.compile(r"(\d{1,2}):(\d{2})")
_NOT_NAME = re.compile(r"[^\w .,'()&/-]")
# Espera máxima que se acepta de OddsPapi cuando pide repetir (RATE_LIMITED)
MAX_RETRY_MS = 10_000


# Quedan peticiones, pero menos que casas por consultar
QUOTA_LOW = "REQUEST_LIMIT_LOW"

# Instantáneas de cuotas para el pase del sábado (contrato v1 con el bot de apuestas, ADR-032)
SNAPSHOT_VERSION = 1
_SLUG = re.compile(r"[^\w.-]+")


class OddsPapiError(Exception):
    """Error de OddsPapi con su código. Nunca lleva la URL, que incluye la clave."""

    def __init__(self, code: str, status: int, retry_ms: int = 0) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_ms = retry_ms


@dataclass(frozen=True)
class Sm1Match:
    jornada: str
    start: datetime


@dataclass(frozen=True)
class Jornada:
    number: str
    first_start: datetime
    last_start: datetime
    matches: int

    @property
    def key(self) -> str:
        """Identifica la jornada en el estado: su número y la temporada (el número se repite).

        No lleva la fecha: si la RFEVB cambia de día el primer partido, sigue siendo la misma
        jornada y no se repiten los avisos ya enviados.
        """
        start = self.first_start
        season = start.year if start.month >= SEASON_START_MONTH else start.year - 1
        return f"{self.number}:{season}"


@dataclass(frozen=True)
class PublishedMatch:
    fixture_id: str
    start: datetime
    home_price: float
    away_price: float
    link: str


@dataclass(frozen=True)
class Sm1Alert:
    text: str
    bookmaker: str = ""  # Casa avisada; vacío si es un aviso de problema
    problem: str = ""  # Problema avisado («jornada:tipo»), para no repetirlo
    snapshot: str = ""  # Instantánea de cuotas guardada con este aviso (nombre del fichero)


def is_enabled(settings: Settings) -> bool:
    """El vigilante solo funciona con la clave de OddsPapi y alguna casa configurada."""
    key = settings.oddspapi_api_key
    return bool(key and key.get_secret_value()) and bool(
        parse_bookmakers(settings.sm1_odds_bookmakers)
    )


def parse_bookmakers(value: str) -> List[str]:
    """«winamax.es, 1xbet» → ["winamax.es", "1xbet"], sin repetidos."""
    seen: List[str] = []
    for item in value.split(","):
        slug = item.strip().lower()
        if slug and slug not in seen:
            seen.append(slug)
    return seen


def parse_links(value: str) -> Dict[str, str]:
    """«winamax.es=https://…,1xbet=https://…» → {casa: enlace}. Solo admite enlaces https."""
    links: Dict[str, str] = {}
    for item in value.split(","):
        slug, _, url = item.partition("=")
        if slug.strip() and url.strip().startswith("https://"):
            links[slug.strip().lower()] = url.strip()
    return links


def parse_start(fecha: str, hora: str) -> Optional[datetime]:
    """«21/11/2026» y «18:00 (19:00 en la Península)» → 21/11/2026 19:00, hora de Madrid."""
    try:
        day = datetime.strptime(fecha.strip(), "%d/%m/%Y")
    except ValueError:
        return None
    found = _PENINSULA_TIME.search(hora) or _TIME.search(hora)
    if not found:
        return None
    hour, minute = int(found.group(1)), int(found.group(2))
    if hour > 23 or minute > 59:
        return None
    return day.replace(hour=hour, minute=minute, tzinfo=RFEVB_TZ)


def upcoming_jornada(matches: Sequence[Sm1Match], now: datetime) -> Optional[Jornada]:
    """La primera jornada cuyo primer partido aún no ha empezado."""
    starts: Dict[str, List[datetime]] = {}
    for match in matches:
        starts.setdefault(match.jornada, []).append(match.start)
    upcoming = [
        Jornada(number, min(times), max(times), len(times))
        for number, times in starts.items()
        if min(times) > now
    ]
    return min(upcoming, key=lambda jornada: jornada.first_start, default=None)


def check_interval(
    now: datetime,
    first_start: datetime,
    start_hours: int,
    fast_hours: int,
    slow_minutes: int,
    fast_minutes: int,
) -> Optional[timedelta]:
    """Cada cuánto revisar ahora; None fuera de [primer partido − start_hours, primer partido)."""
    if not first_start - timedelta(hours=start_hours) <= now < first_start:
        return None
    if now >= first_start - timedelta(hours=fast_hours):
        return timedelta(minutes=fast_minutes)
    return timedelta(minutes=slow_minutes)


def _price(outcome: Any) -> Optional[float]:
    players = outcome.get("players") if isinstance(outcome, dict) else None
    quote: Any = players.get("0") if isinstance(players, dict) else None
    if isinstance(quote, list):
        quote = quote[-1] if quote else None
    try:
        price = float(quote["price"])
    except (TypeError, KeyError, ValueError):
        return None
    return price if math.isfinite(price) and price > 1 else None


def winner_odds(
    fixtures: Sequence[Dict[str, Any]], bookmaker: str, start: datetime, end: datetime
) -> List[PublishedMatch]:
    """Partidos entre `start` y `end` que ya tienen cuota de ganador (1 y 2) en la casa."""
    published: List[PublishedMatch] = []
    for fixture in fixtures:
        try:
            moment = datetime.fromisoformat(str(fixture["startTime"]))
        except (KeyError, ValueError):
            continue
        if moment.tzinfo is None or not start <= moment <= end:
            continue
        odds = (fixture.get("bookmakerOdds") or {}).get(bookmaker) or {}
        outcomes = ((odds.get("markets") or {}).get(WINNER_MARKET_ID) or {}).get("outcomes") or {}
        home, away = (_price(outcomes.get(outcome)) for outcome in WINNER_OUTCOME_IDS)
        if home is None or away is None:
            continue
        published.append(
            PublishedMatch(
                str(fixture.get("fixtureId") or ""),
                moment,
                home,
                away,
                str(odds.get("fixturePath") or ""),
            )
        )
    return sorted(published, key=lambda match: match.start)


def trusted_link(url: str) -> bool:
    """HTTPS hacia una de las casas (`LINK_DOMAINS`) o un subdominio suyo."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(
        host == domain or host.endswith(f".{domain}") for domain in LINK_DOMAINS
    )


def clean_name(text: Any) -> str:
    """Nombre de equipo apto para el aviso y la conversación: sin símbolos raros y corto."""
    name = " ".join(_NOT_NAME.sub(" ", str(text or "")).split())
    return name[:NAME_MAX_CHARS].strip()


def fixture_teams(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """Local y visitante guardados en el estado: lista `[local, visitante]` o texto «A – B»."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        home, away = clean_name(value[0]), clean_name(value[1])
    elif isinstance(value, str) and " – " in value:
        first, _, second = value.partition(" – ")
        home, away = clean_name(first), clean_name(second)
    else:
        return None, None
    return home or None, away or None


def display_names(teams: Dict[str, Any]) -> Dict[str, str]:
    """{fixtureId: [local, visitante]} → {fixtureId: «Local – Visitante»} para el aviso."""
    names: Dict[str, str] = {}
    for fixture_id, value in teams.items():
        home, away = fixture_teams(value)
        if home and away:
            names[fixture_id] = f"{home} – {away}"
    return names


def snapshot_payload(
    bookmaker: str,
    jornada: Jornada,
    published: Sequence[PublishedMatch],
    teams: Dict[str, Any],
    captured: datetime,
) -> Dict[str, Any]:
    """Instantánea v1: cuotas de ganador de una casa para los partidos publicados."""
    matches = []
    for match in published:
        home, away = fixture_teams(teams.get(match.fixture_id))
        matches.append(
            {
                "fixture_id": match.fixture_id,
                "inicio": match.start.isoformat(),
                "local": home,
                "visitante": away,
                "cuota_local": match.home_price,
                "cuota_visitante": match.away_price,
            }
        )
    return {
        "version": SNAPSHOT_VERSION,
        "fuente": "oddspapi",
        "casa": bookmaker,
        "jornada": jornada.number,
        "capturado": captured.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "partidos": matches,
    }


def snapshot_name(bookmaker: str, jornada: str, captured: datetime) -> str:
    """`j{jornada}_{casa}_{AAAAMMDDTHHMMSSZ}.json`, sin caracteres fuera de [\\w.-]."""
    stamp = captured.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"j{_SLUG.sub('_', jornada)}_{_SLUG.sub('_', bookmaker)}_{stamp}.json"


def save_snapshot(directory: str, name: str, payload: Dict[str, Any]) -> Path:
    """Escritura atómica con permisos 0600 en una carpeta 0700.

    El temporal se crea con `mkstemp` (nombre aleatorio, `O_EXCL`, 0600): no sigue un enlace
    simbólico plantado ni pisa otro fichero, y se borra si algo falla. Un precio no finito
    hace fallar el `json.dump` (`allow_nan=False`) en vez de escribir `NaN` o `Infinity`.
    """
    folder = Path(directory).expanduser()
    if not folder.is_absolute():
        raise ValueError("SM1_PREMATCH_DIR debe ser una ruta absoluta")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(folder.stat().st_mode) != 0o700:
        os.chmod(folder, 0o700)
    target = folder / name
    descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    return target


def _store_snapshot(
    settings: Settings,
    bookmaker: str,
    jornada: Jornada,
    published: Sequence[PublishedMatch],
    teams: Dict[str, Any],
    now: datetime,
) -> str:
    """Guarda la instantánea si hay carpeta configurada; devuelve su nombre o vacío."""
    if not settings.sm1_prematch_dir.strip():
        return ""
    name = snapshot_name(bookmaker, jornada.number, now)
    try:
        save_snapshot(
            settings.sm1_prematch_dir,
            name,
            snapshot_payload(bookmaker, jornada, published, teams, now),
        )
    except (OSError, ValueError) as err:
        logger.warning("SM1: no se pudo guardar la instantánea de cuotas (%s).", type(err).__name__)
        return ""
    logger.info("SM1: instantánea de cuotas guardada (%s, %d partidos).", bookmaker, len(published))
    return name


def format_alert(
    bookmaker: str,
    jornada: Jornada,
    published: Sequence[PublishedMatch],
    names: Dict[str, str],
    link: str,
    tz: ZoneInfo,
) -> str:
    """Aviso en HTML: partidos con cuota de ganador, con enlace al evento si OddsPapi lo da."""
    name = escape_html(BOOKMAKER_NAMES.get(bookmaker, bookmaker))
    total = max(jornada.matches, len(published))
    lines = [
        f"🏐 <b>SM1: {name} ya tiene cuotas</b> (jornada {escape_html(jornada.number)})",
        f"Ganador en {len(published)} de {total} partidos:",
    ]
    for match in published:
        local = match.start.astimezone(tz)
        title = escape_html(names.get(match.fixture_id) or "Partido")
        if trusted_link(match.link):
            title = f'<a href="{html.escape(match.link)}">{title}</a>'
        lines.append(
            f"• {WEEKDAYS_SHORT[local.weekday()]} {local:%H:%M} · {title}: "
            f"{spanish_number(match.home_price, 2)} / {spanish_number(match.away_price, 2)}"
        )
    if link:
        lines.append(f'<a href="{html.escape(link)}">Abrir {name}</a>')
    return "\n".join(lines)


def mark_sent(state: Dict[str, Any], alert: Sm1Alert, now: datetime) -> None:
    """Apunta en el estado un aviso ya entregado: esa casa no se vuelve a consultar."""
    if alert.bookmaker:
        state.setdefault("notified", {})[alert.bookmaker] = now.isoformat()
    if alert.problem:
        state["problem"] = alert.problem


# ----------------------------------------------------------------------
# Fuentes
# ----------------------------------------------------------------------


async def _rfevb(client: httpx.AsyncClient, endpoint: str, params: Dict[str, Any]) -> Any:
    response = await client.get(f"{RFEVB_API_URL}/{endpoint}", params=params)
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and "content" in data:
        if (data.get("Error") or {}).get("HasError"):
            raise ValueError("la RFEVB devuelve un error")
        return data["content"]
    return data


async def fetch_schedule(group_id: int, client: httpx.AsyncClient) -> List[Sm1Match]:
    """Partidos pendientes de la jornada actual y de la próxima del grupo de la RFEVB.

    Se piden las dos porque la RFEVB puede pasar a la siguiente jornada el mismo día de juego.
    """
    jornadas: Dict[int, str] = {}
    for endpoint in ("getJornadaActualGrupo", "getJornadaProximaGrupo"):
        jornada = await _rfevb(client, endpoint, {"grupoId": group_id})
        if isinstance(jornada, dict) and jornada.get("id"):
            jornadas[int(jornada["id"])] = str(jornada.get("numero") or jornada["id"])
    matches: List[Sm1Match] = []
    for jornada_id, number in jornadas.items():
        rows = await _rfevb(client, "getPartidosByJornada", {"jornadaId": jornada_id})
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or any(row.get(flag) for flag in SKIPPED_MATCH_FLAGS):
                continue
            start = parse_start(str(row.get("fecha") or ""), str(row.get("hora") or ""))
            if start is not None:
                matches.append(Sm1Match(number, start))
    return matches


async def _oddspapi(
    client: httpx.AsyncClient, api_key: str, endpoint: str, params: Dict[str, Any]
) -> Any:
    """Llamada a OddsPapi; si pide esperar (RATE_LIMITED), espera y repite una vez."""
    for attempt in range(2):
        response = await client.get(
            f"{ODDSPAPI_URL}/{endpoint}", params={**params, "apiKey": api_key}
        )
        try:
            data = response.json()
        except ValueError:
            data = None
        error = data.get("error") if isinstance(data, dict) else None
        if response.status_code < 400 and not error:
            return data
        details = error if isinstance(error, dict) else {}
        try:
            retry_ms = min(max(int(details.get("retryMs") or 0), 0), MAX_RETRY_MS)
        except (TypeError, ValueError):
            retry_ms = 0
        failure = OddsPapiError(
            str(details.get("code") or f"HTTP_{response.status_code}"),
            response.status_code,
            retry_ms,
        )
        if failure.code != "RATE_LIMITED" or attempt:
            raise failure
        await asyncio.sleep(retry_ms / 1000 + 0.5)
    raise AssertionError("inalcanzable")


async def fetch_remaining_requests(client: httpx.AsyncClient, api_key: str) -> Optional[int]:
    """Peticiones que quedan este mes. `/account` no gasta cuota.

    Su respuesta incluye la clave: no se guarda ni se registra.
    """
    data = await _oddspapi(client, api_key, "account", {})
    if not isinstance(data, dict):
        return None
    current = data.get("current_subscription_id")
    for subscription in data.get("subscriptions") or []:
        if isinstance(subscription, dict) and subscription.get("subscription_id") == current:
            try:
                return int(subscription["request_limit"]) - int(subscription["request_count"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


async def fetch_bookmaker_fixtures(
    client: httpx.AsyncClient, api_key: str, bookmaker: str, tournament_id: int
) -> List[Dict[str, Any]]:
    """Próximos partidos del torneo con las cuotas de una casa ([] si aún no tiene ninguno)."""
    try:
        data = await _oddspapi(
            client,
            api_key,
            "odds-by-tournaments",
            {"bookmaker": bookmaker, "tournamentIds": tournament_id},
        )
    except OddsPapiError as err:
        if err.code == "FIXTURE_NOT_FOUND":
            return []
        raise
    return (
        [fixture for fixture in data if isinstance(fixture, dict)] if isinstance(data, list) else []
    )


async def fetch_fixture_names(
    client: httpx.AsyncClient, api_key: str, tournament_id: int, start: datetime, end: datetime
) -> Dict[str, List[str]]:
    """Equipos de los partidos del torneo entre dos fechas: {fixtureId: [local, visitante]}."""
    data = await _oddspapi(
        client,
        api_key,
        "fixtures",
        {
            "tournamentId": tournament_id,
            "from": start.astimezone(UTC).date().isoformat(),
            "to": (end.astimezone(UTC).date() + timedelta(days=1)).isoformat(),
        },
    )
    teams: Dict[str, List[str]] = {}
    for fixture in data if isinstance(data, list) else []:
        if not isinstance(fixture, dict):
            continue
        home = clean_name(fixture.get("participant1Name"))
        away = clean_name(fixture.get("participant2Name"))
        if fixture.get("fixtureId") and home and away:
            teams[str(fixture["fixtureId"])] = [home, away]
    return teams


# ----------------------------------------------------------------------
# Revisión
# ----------------------------------------------------------------------


def _cached_jornada(cached: Dict[str, Any]) -> Optional[Jornada]:
    try:
        return Jornada(
            str(cached["number"]),
            datetime.fromisoformat(cached["first"]),
            datetime.fromisoformat(cached["last"]),
            int(cached["matches"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _cached_schedule(state: Dict[str, Any], now: datetime) -> Tuple[Optional[Jornada], bool]:
    """Jornada guardada y si sirve todavía (calendario reciente y sin empezar)."""
    cached = state.get("schedule") or {}
    jornada = _cached_jornada(cached)
    try:
        fresh = now - datetime.fromisoformat(cached["fetched"]) < SCHEDULE_TTL
    except (KeyError, TypeError, ValueError):
        fresh = False
    return jornada, fresh and (jornada is None or jornada.first_start > now)


def _due(
    state: Dict[str, Any], jornada: Jornada, now: datetime, settings: Settings
) -> Optional[List[str]]:
    """Casas por consultar si ahora toca revisar la jornada; None si no toca."""
    interval = check_interval(
        now,
        jornada.first_start,
        settings.sm1_odds_start_hours,
        settings.sm1_odds_fast_hours,
        settings.sm1_odds_slow_minutes,
        settings.sm1_odds_fast_minutes,
    )
    same = state.get("jornada") == jornada.key
    notified = (state.get("notified") or {}) if same else {}
    pending = [b for b in parse_bookmakers(settings.sm1_odds_bookmakers) if b not in notified]
    if interval is None or not pending:
        return None
    last_check = state.get("last_check") if same else None
    if last_check and now - datetime.fromisoformat(last_check) < interval - CHECK_SLACK:
        return None
    return pending


def needs_network(state: Dict[str, Any], now: datetime, settings: Settings) -> bool:
    """Si esta revisión tiene algo que pedir: el calendario caducado o una consulta que toca."""
    jornada, usable = _cached_schedule(state, now)
    if not usable:
        return True
    return jornada is not None and _due(state, jornada, now, settings) is not None


async def _jornada(
    state: Dict[str, Any], now: datetime, group_id: int, client: httpx.AsyncClient
) -> Optional[Jornada]:
    """Próxima jornada, con el calendario de la RFEVB guardado unas horas en el estado."""
    jornada, usable = _cached_schedule(state, now)
    if usable:
        return jornada
    try:
        jornada = upcoming_jornada(await fetch_schedule(group_id, client), now)
    except (httpx.HTTPError, ValueError) as err:
        logger.warning("SM1: calendario de la RFEVB no disponible (%s).", type(err).__name__)
        return jornada if jornada and jornada.first_start > now else None
    state["schedule"] = {"fetched": now.isoformat()}
    if jornada:
        state["schedule"].update(
            number=jornada.number,
            first=jornada.first_start.isoformat(),
            last=jornada.last_start.isoformat(),
            matches=jornada.matches,
        )
    return jornada


def _problem(state: Dict[str, Any], jornada: Jornada, error: OddsPapiError) -> List[Sm1Alert]:
    """Aviso, una vez por jornada, si se acaba la cuota o OddsPapi rechaza la clave."""
    if error.code == "REQUEST_LIMIT_EXCEEDED":
        kind = "quota"
        reason = "se ha acabado la cuota de OddsPapi de este mes (se renueva el día 1)"
    elif error.code == QUOTA_LOW:
        kind = "quota"
        reason = (
            "a la cuota de OddsPapi de este mes no le quedan peticiones para todas las casas "
            "(se renueva el día 1)"
        )
    elif error.status in (401, 403):
        kind = "auth"
        reason = "OddsPapi rechaza la clave (<code>ODDSPAPI_API_KEY</code>)"
    else:
        logger.warning("SM1: OddsPapi responde con error (%s).", error.code)
        return []
    logger.warning("SM1: no se pueden revisar las cuotas (%s).", error.code)
    key = f"{jornada.key}:{kind}"
    if state.get("problem") == key:
        return []
    text = (
        f"🏐 <b>SM1</b>\n⚠️ No puedo revisar las cuotas de la jornada "
        f"{escape_html(jornada.number)}: {reason}."
    )
    return [Sm1Alert(text, problem=key)]


async def check_sm1_odds(
    state: Dict[str, Any], now: datetime, settings: Settings, client: httpx.AsyncClient
) -> List[Sm1Alert]:
    """Una revisión del vigilante: actualiza `state` y devuelve los avisos que hay que enviar.

    Solo consulta OddsPapi dentro de la ventana previa al primer partido de la jornada y con la
    frecuencia que toca, y solo por las casas que aún no han publicado.
    """
    api_key = settings.oddspapi_api_key.get_secret_value() if settings.oddspapi_api_key else ""
    jornada = await _jornada(state, now, settings.sm1_rfevb_group_id, client)
    if jornada is None:
        return []
    if state.get("jornada") != jornada.key:
        for key in ("notified", "last_check", "names", "problem", "pass_sent"):
            state.pop(key, None)
        state["jornada"] = jornada.key

    pending = _due(state, jornada, now, settings)
    if pending is None:
        return []
    state["last_check"] = now.isoformat()

    try:
        remaining = await fetch_remaining_requests(client, api_key)
    except OddsPapiError as err:
        return _problem(state, jornada, err)
    except (httpx.HTTPError, ValueError) as err:
        logger.warning("SM1: OddsPapi no responde (%s).", type(err).__name__)
        return []
    if remaining is not None and remaining < len(pending):
        code = "REQUEST_LIMIT_EXCEEDED" if remaining <= 0 else QUOTA_LOW
        return _problem(state, jornada, OddsPapiError(code, 429))
    # Peticiones que quedan después de consultar todas las casas: los nombres solo si sobra alguna
    spare = None if remaining is None else remaining - len(pending)

    links = {**BOOKMAKER_LINKS, **parse_links(settings.sm1_odds_links)}
    start, end = jornada.first_start - FIXTURE_MARGIN, jornada.last_start + FIXTURE_MARGIN
    alerts: List[Sm1Alert] = []
    for index, bookmaker in enumerate(pending):
        if index:
            await asyncio.sleep(ODDSPAPI_COOLDOWN_SECONDS)
        try:
            fixtures = await fetch_bookmaker_fixtures(
                client, api_key, bookmaker, settings.sm1_oddspapi_tournament_id
            )
        except OddsPapiError as err:
            alerts += _problem(state, jornada, err)
            continue
        except (httpx.HTTPError, ValueError) as err:
            logger.warning("SM1: OddsPapi no responde (%s).", type(err).__name__)
            continue
        published = winner_odds(fixtures, bookmaker, start, end)
        if not published:
            continue
        # {fixtureId: [local, visitante]} (o «Local – Visitante» en estados antiguos)
        names: Dict[str, Any] = state.get("names") or {}
        # Otra casa puede publicar partidos que la primera aún no tenía: se piden los que falten
        missing = any(match.fixture_id not in names for match in published)
        if missing and (spare is None or spare > 0):
            if spare is not None:
                spare -= 1
            try:
                names = {
                    **names,
                    **await fetch_fixture_names(
                        client, api_key, settings.sm1_oddspapi_tournament_id, start, end
                    ),
                }
                state["names"] = names
            except (OddsPapiError, httpx.HTTPError, ValueError) as err:
                logger.warning(
                    "SM1: nombres de los partidos no disponibles (%s).", type(err).__name__
                )
        logger.info(
            "SM1: %s publica cuotas de %d partidos de la jornada %s.",
            bookmaker,
            len(published),
            jornada.number,
        )
        text = format_alert(
            bookmaker,
            jornada,
            published,
            display_names(names),
            links.get(bookmaker, ""),
            ZoneInfo(settings.timezone),
        )
        snapshot = _store_snapshot(settings, bookmaker, jornada, published, names, now)
        alerts.append(Sm1Alert(text, bookmaker=bookmaker, snapshot=snapshot))
    return alerts
