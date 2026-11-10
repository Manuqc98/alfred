"""Sincronizaciones financieras que Alfred lanza sin LLM (herramientas 🟢 de segundo-cerebro).

Las respuestas de las herramientas no se registran en el log: llevan saldos y posiciones.
"""

import json
import logging
from html import escape
from typing import Any, Dict, List, Optional, Tuple

from alfred.finance.ibkr_report import format_money

logger = logging.getLogger("alfred.finance.update")


def _parse(raw: str) -> Dict[str, Any]:
    """Las herramientas devuelven JSON si todo va bien y texto si fallan."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {"status": "ERROR", "error": (raw or "sin respuesta").strip()[:300]}
    return data if isinstance(data, dict) else {"status": "ERROR", "error": "respuesta inesperada"}


def _ok(data: Dict[str, Any]) -> bool:
    return str(data.get("status", "")).upper() == "SUCCESS"


async def _call(mcp_manager: Any, tool: str) -> Dict[str, Any]:
    try:
        data = _parse(await mcp_manager.call_tool(tool, {}))
    except Exception as err:
        data = {"status": "ERROR", "error": str(err)[:300]}
    logger.info("Sincronización financiera '%s': %s", tool, "ok" if _ok(data) else "fallo")
    return data


async def sync_ibkr(mcp_manager: Any) -> Optional[str]:
    """Descarga el extracto Flex de IBKR. Devuelve el error, o None si fue bien."""
    data = await _call(mcp_manager, "broker_sync")
    return (
        None if _ok(data) else str(data.get("error") or data.get("message") or "error desconocido")
    )


async def update_wealth(mcp_manager: Any) -> str:
    """Importa los extractos del vault, IBKR y los bancos, y resume el patrimonio (HTML)."""
    steps: List[Tuple[str, Dict[str, Any]]] = [
        ("Extractos del vault", await _call(mcp_manager, "finance_sync")),
        ("Interactive Brokers", await _call(mcp_manager, "broker_sync")),
        ("Bancos (Open Banking)", await _call(mcp_manager, "openbanking_sync")),
    ]
    lines = ["💶 <b>Patrimonio actualizado</b>"]
    for label, data in steps:
        if not _ok(data):
            lines.append(
                f"⚠️ {label}: {escape(str(data.get('error') or 'error desconocido')[:160])}"
            )
            continue
        detail = ""
        results = data.get("import_results")
        if isinstance(results, list):
            imported = sum(1 for r in results if str(r.get("status")).upper() == "SUCCESS")
            detail = (
                f" ({imported} importados, {len(results) - imported} ya estaban o se omitieron)"
            )
        lines.append(f"✅ {label}{detail}")

    summary = await _call(mcp_manager, "finance_get_summary")
    if "net_worth" not in summary:
        lines.append("\n⚠️ No se pudo calcular el resumen de patrimonio.")
        return "\n".join(lines)
    lines.append(
        f"\nPatrimonio neto: <b>{format_money(float(summary['net_worth']), 'EUR')}</b>"
        f"\nActivos {format_money(float(summary.get('total_gross_assets', 0)), 'EUR')}"
        f" · Deudas {format_money(float(summary.get('total_liabilities', 0)), 'EUR')}"
    )
    platforms = sorted(
        summary.get("platforms") or [], key=lambda p: p.get("total_assets", 0), reverse=True
    )
    for platform in platforms:
        if platform.get("total_assets"):
            name = escape(str(platform.get("display_name") or platform.get("code")))
            lines.append(f"• {name}: {format_money(float(platform['total_assets']), 'EUR')}")
    return "\n".join(lines)
