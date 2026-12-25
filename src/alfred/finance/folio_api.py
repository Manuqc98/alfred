"""Cliente HTTP local de Folio (solo loopback 127.0.0.1:8791, sin LLM).

Permite flujos cruzados deterministas desde Telegram (importación inmediata tras `#extracto`,
sincronización bajo demanda con `POST /api/v1/sync/all` y generación de enlaces OAuth PSD2 en 1 clic
con `POST /api/v1/sync/banks/auth-url`). Nunca registra tokens, códigos OAuth ni saldos en los logs.
"""

import logging
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

import httpx

from alfred.gateway.formatting import escape_html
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


MAX_SHOWN_WARNINGS = 3
_DETAIL_LIMIT = 160


def _detail(value: Any, limit: int = _DETAIL_LIMIT) -> str:
    """Texto de Folio (que puede citar el fichero) en una línea, recortado y escapado."""
    text = "".join(c for c in " ".join(str(value or "").split()) if c.isprintable())
    return escape_html(text if len(text) <= limit else f"{text[: limit - 1]}…")


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def format_import_result(result: Mapping[str, Any]) -> str:
    """Veredicto de Folio sobre un extracto, en HTML para Telegram.

    Folio es quien convierte, valida e inserta (ADR-029): aquí solo se cuenta lo que respondió.
    Un rechazo nunca se presenta como importado, y el fichero sigue guardado en `Extractos/`.
    """
    status = str(result.get("status") or "").lower()
    http_status = _count(result.get("http_status"))
    if status == "imported" and http_status in (200, 201):
        imported = _count(result.get("linesImported"))
        skipped = _count(result.get("linesSkipped"))
        ignored = _count(result.get("linesIgnored"))
        source = _detail(result.get("source") or "folio", 40)
        lines = [
            f"✅ Folio lo ha importado (<code>{source}</code>): <b>{imported}</b> líneas nuevas"
            + (f", {skipped} ya existentes" if skipped else "")
            + (f", {ignored} ignoradas" if ignored else "")
            + ". Canvas y nota actualizados."
        ]
        warnings = result.get("warnings")
        valid = [
            w for w in (warnings if isinstance(warnings, list) else []) if isinstance(w, Mapping)
        ]
        if valid:
            lines.append(f"⚠️ Folio avisa de {len(valid)} línea(s) que conviene revisar:")
            for warning in valid[:MAX_SHOWN_WARNINGS]:
                line_no = warning.get("lineNo")
                where = f"línea {line_no}: " if _count(line_no) else ""
                lines.append(f"• {where}{_detail(warning.get('message'))}")
            if len(valid) > MAX_SHOWN_WARNINGS:
                lines.append(f"• … y {len(valid) - MAX_SHOWN_WARNINGS} más.")
        return "\n".join(lines)
    if status == "already_imported" and http_status == 200:
        return "ℹ️ Folio indica que este extracto ya estaba importado: no ha cambiado nada."
    if status == "ambiguous":
        raw = result.get("candidates")
        names = ", ".join(_detail(c, 40) for c in (raw if isinstance(raw, list) else [])[:5])
        suffix = f" ({names})" if names else ""
        return (
            f"⚠️ Folio no lo ha importado: el fichero encaja con varios formatos{suffix}. "
            "Sigue guardado en Extractos/."
        )
    if status in ("unrecognized", "unrecognized_format"):
        reason = _detail(result.get("error"))
        return (
            "⚠️ Folio no lo ha importado: no reconoce el formato del fichero"
            + (f" ({reason})" if reason else "")
            + ". Sigue guardado en Extractos/."
        )
    if http_status in (401, 403):
        return "⚠️ Guardado, pero Folio rechazó el token local de Alfred. No se ha importado."
    reason = _detail(result.get("error")) or (
        f"HTTP {http_status}" if http_status else "sin respuesta"
    )
    return f"⚠️ Guardado, pero Folio no lo ha importado ({reason})."
