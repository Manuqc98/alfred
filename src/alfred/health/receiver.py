"""Receptor HTTPS de los datos de salud que envía la app «Alfred Salud» desde el móvil.

Es el único puerto que Alfred abre en la red local (ADR-019), así que se limita al mínimo: una
sola ruta (`POST /health/v1`), TLS con un certificado propio que la app tiene fijado, token y
solo direcciones de la red local. Los logs registran recuentos, nunca valores.
"""

import hmac
import ipaddress
import logging
import ssl
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Union

from aiohttp import web
from pydantic import ValidationError

from alfred.config import Settings
from alfred.health.schema import HealthPayload
from alfred.health.store import HEALTH_STATE_KEY, ingest
from alfred.memory.db import set_state

logger = logging.getLogger(__name__)

HEALTH_PATH = "/health/v1"
MAX_BODY_BYTES = 2 * 1024 * 1024
CERT_FILE = "cert.pem"
KEY_FILE = "key.pem"

Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def parse_networks(raw: str) -> List[Network]:
    """Redes CIDR separadas por comas. Lanza ValueError si alguna no es válida."""
    return [ipaddress.ip_network(part.strip()) for part in raw.split(",") if part.strip()]


def is_local_address(address: Optional[str], networks: Sequence[Network] = ()) -> bool:
    """El propio equipo o la red local (las `networks` dadas, o cualquier red privada)."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    if networks:
        # Fuera de casa, otra red privada (un Wi-Fi público) no basta
        return any(ip in network for network in networks)
    return ip.is_private


def build_app(db_path: Path, token: str, networks: Sequence[Network] = ()) -> web.Application:
    expected = f"Bearer {token}".encode()

    async def receive(request: web.Request) -> web.Response:
        # Origen y token antes de leer el cuerpo
        if not is_local_address(request.remote, networks):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        # aiohttp decodifica las cabeceras con surrogateescape: un byte no UTF-8 no debe dar un 500
        provided = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(provided, expected):
            logger.warning("Salud: envío rechazado por token incorrecto.")
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        body = await request.read()  # Más de MAX_BODY_BYTES: aiohttp responde 413
        try:
            payload = HealthPayload.model_validate_json(body)
        except ValidationError as err:
            # Solo la ruta de cada campo, sin sus valores
            fields = sorted({".".join(str(part) for part in e["loc"]) for e in err.errors()})
            logger.warning("Salud: datos rechazados (errores de formato: %d).", err.error_count())
            return web.json_response(
                {"ok": False, "error": "invalid", "fields": fields[:20]}, status=400
            )

        counts = await ingest(db_path, payload)
        received_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await set_state(db_path, HEALTH_STATE_KEY, received_at)
        summary = ", ".join(f"{kind}: {n}" for kind, n in sorted(counts.items())) or "sin registros"
        logger.info("Salud: %d días recibidos (%s).", len(payload.days), summary)
        return web.json_response({"ok": True, "days": len(payload.days), "records": counts})

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    app.router.add_post(HEALTH_PATH, receive)
    return app


class HealthReceiver:
    """Servidor HTTPS del receptor, con arranque y parada para el ciclo de vida del bot."""

    def __init__(
        self,
        db_path: Path,
        host: str,
        port: int,
        token: str,
        tls_dir: Path,
        networks: Sequence[Network] = (),
    ) -> None:
        self.db_path = db_path
        self.host = host
        self.port = port
        self.token = token
        self.tls_dir = tls_dir
        self.networks = list(networks)
        self._runner: Optional[web.AppRunner] = None

    @classmethod
    def from_settings(cls, settings: Settings) -> Optional["HealthReceiver"]:
        """Receptor configurado, o None si está desactivado o le falta algo (fail-closed)."""
        if settings.health_receiver_port <= 0:
            return None
        token = (
            settings.health_webhook_token.get_secret_value()
            if settings.health_webhook_token
            else ""
        )
        tls_dir = settings.health_tls_dir
        if len(token) < 32 or not tls_dir:
            logger.warning(
                "Receptor de salud desactivado: falta HEALTH_WEBHOOK_TOKEN (32+ caracteres) o HEALTH_TLS_DIR."
            )
            return None
        if not (tls_dir / CERT_FILE).is_file() or not (tls_dir / KEY_FILE).is_file():
            logger.warning(
                "Receptor de salud desactivado: faltan %s o %s en HEALTH_TLS_DIR.",
                CERT_FILE,
                KEY_FILE,
            )
            return None
        if (tls_dir / KEY_FILE).stat().st_mode & 0o077:
            logger.warning(
                "Receptor de salud desactivado: %s no puede ser legible por otros (chmod 600).",
                KEY_FILE,
            )
            return None
        try:
            networks = parse_networks(settings.health_allowed_networks)
        except ValueError:
            logger.warning("Receptor de salud desactivado: HEALTH_ALLOWED_NETWORKS no es válida.")
            return None
        return cls(
            settings.database_path,
            settings.health_receiver_host,
            settings.health_receiver_port,
            token,
            tls_dir,
            networks,
        )

    def _ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.tls_dir / CERT_FILE, self.tls_dir / KEY_FILE)
        return context

    async def start(self) -> None:
        context = self._ssl_context()
        runner = web.AppRunner(build_app(self.db_path, self.token, self.networks), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, self.host, self.port, ssl_context=context).start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner = runner
        logger.info("Receptor de salud escuchando en %s:%d (HTTPS).", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
