"""Latido externo («hombre muerto», ADR-036): Alfred avisa a un servicio de que sigue vivo.

Alfred no puede avisar de su propia caída ni de que el portátil se ha apagado. Con una URL de
latido (Healthchecks.io o compatible), hace una petición GET vacía cada pocos minutos; si dejan de
llegar, es ese servicio quien avisa al usuario por su cuenta.

La URL lleva el identificador secreto de la comprobación: nunca se registra en el log. La petición
no envía datos de Alfred (ni cuerpo, ni parámetros, ni cabeceras propias).
"""

import logging
import re
from typing import Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("alfred.system.deadman")

PING_TIMEOUT = httpx.Timeout(10.0)
MAX_URL_LENGTH = 300
USER_AGENT = "deadman-ping"
# Etiquetas ASCII separadas por puntos y un dominio de primer nivel de solo letras: sin punto
# final, sin IP (decimal, abreviada o hexadecimal) y sin caracteres que el DNS no admite
_PUBLIC_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}")
_LOCAL_SUFFIXES = frozenset(
    {"localhost", "local", "internal", "lan", "home", "arpa", "intranet", "corp", "test", "invalid"}
)


def validate_ping_url(url: str) -> Optional[str]:
    """Devuelve la URL limpia si sirve como latido, o None.

    Solo `https://` en el puerto 443, con un nombre de dominio que termine en un dominio de primer
    nivel alfabético, sin usuario ni contraseña, sin parámetros ni fragmento. Eso descarta las IP
    en cualquier notación, `localhost` y los nombres de red local, y que el latido lleve datos
    añadidos. No se resuelve el DNS: un dominio público que apunte a una IP privada no se detecta.
    """
    candidate = (url or "").strip()
    if not candidate or len(candidate) > MAX_URL_LENGTH:
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in candidate):
        return None
    try:
        parts = urlsplit(candidate)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not host or parts.username or parts.password:
        return None
    if parts.query or parts.fragment or port not in (None, 443):
        return None
    if len(host) > 253 or not _PUBLIC_HOST.fullmatch(host):
        return None
    if host.rsplit(".", 1)[-1] in _LOCAL_SUFFIXES or host.endswith(".home.arpa"):
        return None
    return candidate


def _silence_request_logs() -> None:
    """httpx registra cada URL en INFO: aquí la URL es el secreto, así que se deja en WARNING
    aunque quien use este módulo no haya configurado el log como `main.py`."""
    for name in ("httpx", "httpcore"):
        http_logger = logging.getLogger(name)
        if http_logger.getEffectiveLevel() < logging.WARNING:
            http_logger.setLevel(logging.WARNING)


async def send_ping(url: str, client: Optional[httpx.AsyncClient] = None) -> bool:
    """Envía un latido. Devuelve False ante cualquier fallo, sin lanzar ni registrar la URL."""
    clean = validate_ping_url(url)
    if clean is None:
        return False
    _silence_request_logs()
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=PING_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        response = await http.get(clean)
    except Exception as err:  # También InvalidURL o IDNA: nunca debe salir de aquí
        logger.warning("Latido externo: no se pudo enviar (%s).", type(err).__name__)
        return False
    finally:
        if owns_client:
            await http.aclose()
    if response.status_code // 100 != 2:
        logger.warning("Latido externo: el servicio respondió %d.", response.status_code)
        return False
    return True
