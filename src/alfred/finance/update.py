"""Resumen de patrimonio que Alfred lee de Folio sin LLM (botón «📊 Actualizar patrimonio»).

Folio (ADR-028/029) es la única fuente financiera: Alfred no sincroniza ni importa nada, solo lee
sus vistas con las herramientas `ledger_*` de solo lectura. Las respuestas no se registran en el
log: llevan saldos.
"""

import logging
from datetime import datetime
from html import escape
from typing import Any, Dict, List, Mapping, Optional

from alfred.finance.ibkr_report import (
    as_float,
    folio_provider_label,
    format_day,
    format_money,
    net_worth_days,
)

logger = logging.getLogger("alfred.finance.update")

FOLIO_SERVER = "folio"
FOLIO_UNAVAILABLE = (
    "💶 <b>Patrimonio</b>\n⚠️ No he podido consultar Folio. Comprueba que su servicio está en "
    "marcha y vuelve a intentarlo."
)


async def folio_json(
    mcp_manager: Any, tool: str, arguments: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Llama a una herramienta de Folio; si arrancó después que Alfred, reconecta antes."""
    if not mcp_manager.has_tool(tool):
        await mcp_manager.connect_server(FOLIO_SERVER)
    return await mcp_manager.call_json(tool, arguments)


async def _optional(mcp_manager: Any, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return await folio_json(mcp_manager, tool, arguments)
    except Exception as err:
        logger.info("Patrimonio: '%s' de Folio no respondió (%s).", tool, type(err).__name__)
        return {}


def _consent_lines(report: Mapping[str, Any]) -> List[str]:
    lines = []
    for item in report.get("consents") or []:
        if not isinstance(item, Mapping) or not item.get("provider"):
            continue
        label = escape(folio_provider_label(str(item["provider"])))
        status = str(item.get("status") or "").lower()
        if status == "active":
            days = item.get("daysRemaining")
            detail = (
                f"activo, caduca en {int(as_float(days))} días" if days is not None else "activo"
            )
            icon = "✅"
        else:
            detail = "caducado" if status == "expired" else "necesita reautorización"
            icon = "⚠️"
        synced = _short_moment(item.get("lastSyncedAt"))
        lines.append(
            f"{icon} {label}: {detail}" + (f" · última sincronización {synced}" if synced else "")
        )
    return lines


def _short_moment(raw: Any) -> str:
    """Instante ISO de Folio → `DD/MM/YYYY`; vacío si falta o no es válido."""
    if not raw or not isinstance(raw, str):
        return ""
    try:
        return f"{datetime.fromisoformat(raw.replace('Z', '+00:00')):%d/%m/%Y}"
    except ValueError:
        return ""


async def update_wealth(mcp_manager: Any) -> str:
    """Resume desde Folio el patrimonio neto, su desglose por proveedor y el estado de los datos."""
    try:
        report = await folio_json(mcp_manager, "ledger_net_worth")
        days = net_worth_days(report)
        latest = days[0]
        net_worth = float(latest["netWorthEur"])
    except Exception as err:
        logger.warning("Patrimonio: no se pudo consultar Folio (%s).", type(err).__name__)
        return FOLIO_UNAVAILABLE

    currency = str(report.get("baseCurrency") or "EUR")
    lines = [
        f"💶 <b>Patrimonio</b> · Folio, al {format_day(latest.get('date'))}",
        f"\nPatrimonio neto: <b>{format_money(net_worth, currency)}</b>"
        f"\nActivos {format_money(as_float(latest.get('assetsEur')), currency)}"
        f" · Deudas {format_money(as_float(latest.get('liabilitiesEur')), currency)}",
    ]
    providers = sorted(
        (r for r in latest.get("byProvider") or [] if isinstance(r, Mapping) and r.get("provider")),
        key=lambda r: as_float(r.get("assetsEur")),
        reverse=True,
    )
    for row in providers:
        assets, debt = as_float(row.get("assetsEur")), as_float(row.get("liabilitiesEur"))
        if not assets and not debt:
            continue
        line = (
            f"• {escape(folio_provider_label(str(row['provider'])))}: "
            f"{format_money(as_float(row.get('netWorthEur')), currency)}"
        )
        if debt:
            line += (
                f" (activos {format_money(assets, currency)}, deuda {format_money(debt, currency)})"
            )
        lines.append(line)

    consents = _consent_lines(await _optional(mcp_manager, "ledger_consents", {}))
    if consents:
        lines.append("\n🔐 <b>Consentimientos bancarios</b>")
        lines += consents
    imports = (await _optional(mcp_manager, "ledger_import_status", {"limit": 1})).get("imports")
    if isinstance(imports, list) and imports and isinstance(imports[0], Mapping):
        last = imports[0]
        when = _short_moment(last.get("importedAt"))
        source = escape(str(last.get("source") or "?"))
        lines.append(f"\n📥 Última importación: {source}" + (f" el {when}" if when else ""))
    return "\n".join(lines)
