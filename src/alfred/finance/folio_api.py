"""Cliente HTTP local de Folio (solo loopback 127.0.0.1:8791, sin LLM).

Permite flujos cruzados deterministas desde Telegram (importación inmediata tras `#extracto`,
sincronización bajo demanda con `POST /api/v1/sync/all` y generación de enlaces OAuth PSD2 en 1 clic
con `POST /api/v1/sync/banks/auth-url`). Nunca registra tokens, códigos OAuth ni saldos en los logs.
"""

import logging
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from alfred.mcp.client import LOOPBACK_HOSTS, read_token_file

logger = logging.getLogger("alfred.finance.folio_api")

DEFAULT_FOLIO_BASE_URL = "http://127.0.0.1:8791"
PSD2_PROVIDERS = frozenset({"ing", "kutxabank", "n26"})
_API_TIMEOUT = httpx.Timeout(connect=5.0, read=90.0, write=10.0, pool=5.0)


def _validate_base_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ValueError("La URL de la API local de Folio debe ser http:// en loopback.")
    return base_url.rstrip("/")


def _load_headers(token_path: str) -> Dict[str, str]:
    token = read_token_file(token_path)
    if not token:
        raise RuntimeError("No se encontró el token local de Folio.")
    return {"Authorization": f"Bearer {token}"}


async def _post_json(
    path: str,
    payload: Optional[Dict[str, Any]],
    *,
    token_path: str,
    base_url: str = DEFAULT_FOLIO_BASE_URL,
) -> tuple[int, Dict[str, Any]]:
    root = _validate_base_url(base_url)
    headers = _load_headers(token_path)
    async with httpx.AsyncClient(
        headers=headers, timeout=_API_TIMEOUT, follow_redirects=False, trust_env=False
    ) as client:
        response = await client.post(f"{root}{path}", json=payload)
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


async def import_extract(
    file_name: str,
    *,
    token_path: str,
    base_url: str = DEFAULT_FOLIO_BASE_URL,
) -> Dict[str, Any]:
    """Solicita a Folio importar un fichero ya guardado en `Extractos/` (incl. PDF ING y XLS)."""
    clean_name = file_name.strip()
    if (
        not clean_name
        or clean_name in {".", ".."}
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
        or any(ord(c) < 32 for c in clean_name)
    ):
        raise ValueError("Nombre de fichero no válido para importar en Folio.")
    status_code, body = await _post_json(
        "/api/v1/imports",
        {"fileName": clean_name},
        token_path=token_path,
        base_url=base_url,
    )
    return {**body, "http_status": status_code}


async def sync_all(
    *,
    token_path: str,
    base_url: str = DEFAULT_FOLIO_BASE_URL,
) -> Dict[str, Any]:
    """Ejecuta `POST /api/v1/sync/all` en Folio (IBKR + Bancos + TR + exportación Canvas/Obsidian)."""
    status_code, body = await _post_json(
        "/api/v1/sync/all",
        None,
        token_path=token_path,
        base_url=base_url,
    )
    return {**body, "http_status": status_code}


async def start_bank_auth(
    provider: str,
    *,
    token_path: str,
    base_url: str = DEFAULT_FOLIO_BASE_URL,
) -> Dict[str, Any]:
    """Genera el enlace OAuth PSD2 de 1 clic para renovar `ing`, `kutxabank` o `n26`."""
    slug = provider.strip().lower()
    if slug not in PSD2_PROVIDERS:
        raise ValueError("Proveedor bancario no compatible con reautorización PSD2.")
    status_code, body = await _post_json(
        "/api/v1/sync/banks/auth-url",
        {"provider": slug},
        token_path=token_path,
        base_url=base_url,
    )
    return {**body, "http_status": status_code}
