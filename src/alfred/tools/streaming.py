"""Herramienta interna watchlist_streaming: dónde ver la watchlist de Letterboxd (TMDB, ADR-040).

Lee la watchlist de la SQLite que sincroniza `segundo-cerebro` (`letterboxd.sqlite`, en solo
lectura), identifica cada película en TMDB por título y año y consulta en qué plataformas de
suscripción (`flatrate`) está en la región configurada. TMDB toma esos datos de JustWatch.

- Sin `TMDB_API_TOKEN` no hay red: la herramienta explica cómo configurarlo.
- Host fijo, token en la cabecera (nunca en la URL ni en el log), sin redirecciones ni proxies.
- Las plataformas salen de una tabla cerrada: el texto que se muestra no viene de TMDB.
- Caché en `kv_state`: plataformas 7 días, id de TMDB para siempre, «sin identificar» 30 días.
"""

import asyncio
import logging
import re
import sqlite3
import stat
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from alfred.llm.types import ToolSpec
from alfred.memory.db import get_json_state, set_state
from alfred.proactivity.watch import dump_json
from alfred.tools.registry import LocalTool

logger = logging.getLogger("alfred.tools.streaming")

API_ROOT = "https://api.themoviedb.org/3"
REQUEST_TIMEOUT_SECONDS = 8.0
MAX_CONCURRENCY = 6
TOTAL_DEADLINE_SECONDS = 25.0
CACHE_KEY = "watchlist_streaming_cache"
PROVIDERS_TTL = timedelta(days=7)
UNIDENTIFIED_TTL = timedelta(days=30)
MAX_FILMS = 500
TITLE_MAX_CHARS = 80
FOOTER = "Datos: TMDB / JustWatch"

# Clave → (nombre que se muestra, fragmentos del nombre del proveedor en TMDB)
PLATFORMS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "netflix": ("Netflix", ("netflix",)),
    "prime": ("Prime Video", ("amazon prime video",)),
    "disney": ("Disney+", ("disney plus", "disney+")),
    "hbo": ("HBO Max", ("hbo max", "max")),
    "appletv": ("Apple TV+", ("apple tv plus", "apple tv+")),
    "skyshowtime": ("SkyShowtime", ("skyshowtime",)),
    "mubi": ("MUBI", ("mubi",)),
    "movistar": ("Movistar Plus+", ("movistar",)),
    "filmin": ("Filmin", ("filmin",)),
}
_REGION = re.compile(r"[A-Z]{2}")
_YEAR = re.compile(r"\d{4}")
_NOT_TITLE = re.compile(r"[^\w .,:;'!?()&/+-]")

NO_TOKEN_TEXT = (
    "No puedo consultar las plataformas: falta el token de TMDB. Crea una cuenta gratuita en "
    "themoviedb.org, copia en Ajustes → API el «token de acceso de lectura de la API» y ponlo en "
    "TMDB_API_TOKEN del .env de Alfred; después reinicia Alfred."
)


@dataclass(frozen=True)
class Film:
    title: str
    year: Optional[int]

    @property
    def key(self) -> str:
        return f"{normalize(self.title)}|{self.year or ''}"


def normalize(text: str) -> str:
    """Título comparable: sin tildes, mayúsculas ni signos."""
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^\w]+", " ", plain).split())


def clean_title(value: Any) -> str:
    title = " ".join(_NOT_TITLE.sub(" ", str(value or "")).split())
    return title[:TITLE_MAX_CHARS].strip()


def parse_platforms(raw: str) -> Tuple[str, ...]:
    """Claves pedidas en STREAMING_PLATFORMS (las desconocidas se ignoran); vacío = todas."""
    wanted = [item.strip().lower() for item in (raw or "").split(",") if item.strip()]
    keys = tuple(key for key in PLATFORMS if key in wanted)
    return keys or tuple(PLATFORMS)


def platform_keys(providers: Sequence[Any], allowed: Sequence[str]) -> List[str]:
    """Plataformas de la tabla cerrada que aparecen en la lista `flatrate` de TMDB."""
    names = [
        normalize(str(item.get("provider_name") or ""))
        for item in providers
        if isinstance(item, Mapping)
    ]
    # Los «canales» de Amazon (p. ej. «Max Amazon Channel») son suscripciones añadidas: no cuentan.
    # shortcut: se casa por nombre con una tabla cerrada; una plataforma renombrada no aparece
    # hasta añadirla (complejidad sencilla: casar por `provider_id` de TMDB)
    names = [name for name in names if "channel" not in name.split()]
    found: List[str] = []
    for key in allowed:
        patterns = [normalize(p) for p in PLATFORMS[key][1]]
        for name in names:
            if any(name == p or name.startswith(f"{p} ") for p in patterns):
                found.append(key)
                break
    return found


def pick_movie(results: Any, film: Film) -> Optional[int]:
    """Id de TMDB solo si el título normalizado coincide y el año difiere como mucho en uno."""
    if film.year is None or not isinstance(results, list):
        return None
    wanted = normalize(film.title)
    for item in results:
        if not isinstance(item, Mapping):
            continue
        titles = {
            normalize(str(item.get("title") or "")),
            normalize(str(item.get("original_title") or "")),
        }
        release = str(item.get("release_date") or "")[:4]
        movie_id = item.get("id")
        if wanted not in titles or not _YEAR.fullmatch(release):
            continue
        if isinstance(movie_id, int) and not isinstance(movie_id, bool) and movie_id > 0:
            if abs(int(release) - film.year) <= 1:
                return movie_id
    return None


# ----------------------------------------------------------------------
# Watchlist de Letterboxd (solo lectura)
# ----------------------------------------------------------------------


def letterboxd_path(vault_path: Path, relative: str) -> Path:
    """Ruta relativa dentro del vault, a un fichero regular y sin enlaces simbólicos."""
    rel = (relative or "").strip()
    if not rel or Path(rel).is_absolute():
        raise ValueError("LETTERBOXD_DB_PATH debe ser relativa al vault")
    root = Path(vault_path).resolve()
    candidate = root / rel
    if candidate.resolve() != candidate or root not in candidate.parents:
        raise ValueError("LETTERBOXD_DB_PATH queda fuera del vault o pasa por un enlace")
    info = candidate.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("la base de datos de Letterboxd no es un fichero normal")
    return candidate


def read_watchlist(path: Path) -> Tuple[List[Film], str]:
    """Películas de la watchlist y fecha de la última sincronización (AAAA-MM-DD o "")."""
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2.0)
    try:
        rows = db.execute(
            "SELECT title, release_year FROM films WHERE status = 'watchlist' "
            "ORDER BY title LIMIT ?",
            (MAX_FILMS,),
        ).fetchall()
        synced_row = db.execute(
            "SELECT MAX(updated_at) FROM films WHERE status = 'watchlist'"
        ).fetchone()
    finally:
        db.close()
    films: List[Film] = []
    for title_raw, year_raw in rows:
        title = clean_title(title_raw)
        year_text = str(year_raw or "").strip()[:4]
        if title:
            films.append(Film(title, int(year_text) if _YEAR.fullmatch(year_text) else None))
    synced = str(synced_row[0] or "")[:10] if synced_row else ""
    return films, synced if re.fullmatch(r"\d{4}-\d{2}-\d{2}", synced) else ""


# ----------------------------------------------------------------------
# Caché y consultas a TMDB
# ----------------------------------------------------------------------


def _parse_moment(raw: Any) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def needs_lookup(entry: Optional[Mapping[str, Any]], region: str, now: datetime) -> bool:
    """Si la película hay que consultarla en TMDB en esta pasada."""
    if not isinstance(entry, Mapping):
        return True
    if entry.get("id") is None:
        until = _parse_moment(entry.get("unidentified_until"))
        return until is None or now >= until
    checked = _parse_moment(entry.get("checked"))
    return entry.get("region") != region or checked is None or now - checked >= PROVIDERS_TTL


def build_client(token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=API_ROOT,
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )


async def _get_json(client: httpx.AsyncClient, path: str, params: Mapping[str, Any]) -> Any:
    response = await client.get(path, params=dict(params))
    response.raise_for_status()
    return response.json()


async def lookup(
    client: httpx.AsyncClient,
    film: Film,
    entry: Optional[Mapping[str, Any]],
    region: str,
    now: datetime,
) -> Dict[str, Any]:
    """Nueva entrada de caché de la película (id, plataformas y fechas)."""
    movie_id = entry.get("id") if isinstance(entry, Mapping) else None
    if not isinstance(movie_id, int):
        if film.year is None:  # Sin año no se identifica con seguridad: ni se consulta
            return {"id": None, "unidentified_until": (now + UNIDENTIFIED_TTL).isoformat()}
        data = await _get_json(
            client,
            "/search/movie",
            {"query": film.title, "year": film.year, "include_adult": "false"},
        )
        movie_id = pick_movie(data.get("results") if isinstance(data, Mapping) else None, film)
        if movie_id is None:
            return {"id": None, "unidentified_until": (now + UNIDENTIFIED_TTL).isoformat()}
    data = await _get_json(client, f"/movie/{int(movie_id)}/watch/providers", {})
    results = data.get("results") if isinstance(data, Mapping) else None
    country = results.get(region) if isinstance(results, Mapping) else None
    flatrate = country.get("flatrate") if isinstance(country, Mapping) else None
    return {
        "id": int(movie_id),
        "region": region,
        "checked": now.isoformat(),
        "providers": platform_keys(
            flatrate if isinstance(flatrate, list) else [], tuple(PLATFORMS)
        ),
    }


async def refresh_cache(
    client: httpx.AsyncClient,
    films: Sequence[Film],
    cache: Dict[str, Any],
    region: str,
    now: datetime,
    *,
    deadline: float = TOTAL_DEADLINE_SECONDS,
) -> int:
    """Consulta lo que falta (como mucho 6 a la vez y `deadline` en total). Devuelve las pendientes."""
    todo = [film for film in films if needs_lookup(cache.get(film.key), region, now)]
    if not todo:
        return 0
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

    async def one(film: Film) -> None:
        async with semaphore:
            try:
                cache[film.key] = await lookup(client, film, cache.get(film.key), region, now)
            except (httpx.HTTPError, ValueError) as err:
                logger.info("TMDB: no se pudo consultar una película (%s).", type(err).__name__)

    tasks = [asyncio.ensure_future(one(film)) for film in todo]
    _, pending = await asyncio.wait(tasks, timeout=deadline)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return sum(1 for film in todo if needs_lookup(cache.get(film.key), region, now))


def format_report(
    films: Sequence[Film],
    cache: Mapping[str, Any],
    allowed: Sequence[str],
    synced: str,
    unchecked: int,
) -> str:
    groups: Dict[str, List[str]] = {key: [] for key in allowed}
    unidentified = 0
    for film in films:
        entry = cache.get(film.key)
        if not isinstance(entry, Mapping):
            continue
        if entry.get("id") is None:
            unidentified += 1
            continue
        label = f"{film.title} ({film.year})" if film.year else film.title
        for key in entry.get("providers") or []:
            if key in groups:
                groups[key].append(label)
    lines = [
        f"Watchlist de Letterboxd: {len(films)} películas"
        + (f" (sincronizada el {synced})" if synced else "")
        + "."
    ]
    any_found = False
    for key, titles in groups.items():
        if titles:
            any_found = True
            lines.append(f"{PLATFORMS[key][0]} ({len(titles)}): {'; '.join(titles)}")
    if not any_found:
        lines.append("Ninguna está ahora en las plataformas de suscripción vigiladas.")
    if unidentified:
        lines.append(f"{unidentified} sin identificar en TMDB.")
    if unchecked:
        lines.append(f"{unchecked} sin comprobar todavía (vuelve a preguntar en un rato).")
    lines.append(FOOTER)
    return "\n".join(lines)


def build_streaming_tools(settings: Any) -> List[LocalTool]:
    async def watchlist_streaming(args: Dict[str, Any]) -> str:
        del args
        secret = settings.tmdb_api_token
        token = secret.get_secret_value().strip() if secret else ""
        if not token:
            return NO_TOKEN_TEXT
        region = str(settings.streaming_region or "").strip().upper()
        if not _REGION.fullmatch(region):
            return "STREAMING_REGION no es un código de país de dos letras (p. ej. ES)."
        try:
            path = letterboxd_path(settings.vault_path, settings.letterboxd_db_path)
            films, synced = await asyncio.to_thread(read_watchlist, path)
        except (OSError, ValueError, sqlite3.Error) as err:
            logger.warning("Watchlist: no se pudo leer Letterboxd (%s).", type(err).__name__)
            return "No puedo leer la watchlist de Letterboxd del vault (sincronízala con letterboxd_sync)."
        if not films:
            return "La watchlist de Letterboxd está vacía."
        cache: Dict[str, Any] = await get_json_state(settings.database_path, CACHE_KEY, {})
        if not isinstance(cache, dict):
            cache = {}
        now = datetime.now(timezone.utc)
        started = time.monotonic()
        async with build_client(token) as client:
            unchecked = await refresh_cache(client, films, cache, region, now)
        logger.info(
            "Watchlist: %d películas revisadas en %.1f s.", len(films), time.monotonic() - started
        )
        keep = {film.key for film in films}
        await set_state(
            settings.database_path,
            CACHE_KEY,
            dump_json({k: v for k, v in cache.items() if k in keep}, sort_keys=True),
        )
        return format_report(
            films, cache, parse_platforms(settings.streaming_platforms), synced, unchecked
        )

    return [
        LocalTool(
            spec=ToolSpec(
                name="watchlist_streaming",
                description=(
                    "En qué plataformas de streaming por suscripción se pueden ver ahora las "
                    "películas de la watchlist de Letterboxd del usuario (datos de TMDB/JustWatch)."
                ),
                parameters={"type": "object", "properties": {}},
            ),
            handler=watchlist_streaming,
        )
    ]
