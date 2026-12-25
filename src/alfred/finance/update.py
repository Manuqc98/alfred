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


def _kpi_lines(kpis: Mapping[str, Any], currency: str) -> List[str]:
    if not kpis:
        return []
    lines: List[str] = []
    liq = kpis.get("liquidityPct")
    debt = kpis.get("debtToAssetsPct")
    if liq is not None and debt is not None:
        lines.append(f"• Liquidez: {as_float(liq):.1f}% · Deuda/Activos: {as_float(debt):.1f}%")
    ibkr_lev = kpis.get("ibkrLeveragePct")
    if ibkr_lev is not None:
        lines.append(f"• Apalancamiento IBKR: {as_float(ibkr_lev):.1f}%")
    ef_goal = kpis.get("emergencyFundGoalEur")
    if ef_goal:
        ef_cur = as_float(kpis.get("emergencyFundCurrentEur"))
        ef_pct = as_float(kpis.get("emergencyFundProgressPct"))
        lines.append(
            f"• Fondo emergencia: {format_money(ef_cur, currency)} / "
            f"{format_money(as_float(ef_goal), currency)} ({ef_pct:.1f}%)"
        )
    nw_goal = kpis.get("netWorthGoalEur")
    if nw_goal:
        nw_pct = as_float(kpis.get("netWorthProgressPct"))
        lines.append(
            f"• Objetivo patrimonio ({format_money(as_float(nw_goal), currency)}): {nw_pct:.1f}%"
        )
    curr_spend = kpis.get("currentMonthSpendingEur")
    if curr_spend is not None:
        delta = kpis.get("spendingDeltaPct")
        delta_txt = f" ({as_float(delta):+.1f}% vs mes ant.)" if delta is not None else ""
        lines.append(f"• Gasto mes actual: {format_money(as_float(curr_spend), currency)}{delta_txt}")
    return lines


def format_sync_summary(result: Mapping[str, Any]) -> str:
    """Formatea en HTML el resultado de `POST /api/v1/sync/all` (sin saldos ni secretos)."""
    ibkr = result.get("ibkr") if isinstance(result.get("ibkr"), Mapping) else {}
    banks = result.get("banks") if isinstance(result.get("banks"), Mapping) else {}
    tr = result.get("tradeRepublic") if isinstance(result.get("tradeRepublic"), Mapping) else {}
    obs = result.get("obsidian") if isinstance(result.get("obsidian"), Mapping) else {}
    canvas = obs.get("canvas") if isinstance(obs.get("canvas"), Mapping) else {}

    def _badge(status: str) -> str:
        s = status.lower()
        if s in {"ok", "imported", "up_to_date", "written"}:
            return "✅"
        if s in {"needs_reauth", "expired", "partial"}:
            return "⚠️"
        if s in {"skipped", "disabled", "not_configured"}:
            return "⏭️"
        return "❌"

    ibkr_st = str(ibkr.get("status") or "?")
    banks_st = str(banks.get("status") or "?")
    tr_st = str(tr.get("status") or "?")
    canvas_st = str(canvas.get("status") or obs.get("status") or "?")

    lines = [
        "🔄 <b>Sincronización Folio</b>",
        f"{_badge(ibkr_st)} IBKR: <code>{escape(ibkr_st)}</code>",
        f"{_badge(banks_st)} Bancos PSD2: <code>{escape(banks_st)}</code>",
        f"{_badge(tr_st)} Trade Republic: <code>{escape(tr_st)}</code>",
        f"{_badge(canvas_st)} Canvas Obsidian: <code>{escape(canvas_st)}</code>",
    ]
    return "\n".join(lines)


async def update_wealth(mcp_manager: Any) -> str:
    """Resume desde Folio el patrimonio neto, KPIs, desglose por proveedor y estado de los datos."""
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

    kpi_lines = _kpi_lines(await _optional(mcp_manager, "ledger_kpis", {}), currency)
    if kpi_lines:
        lines.append("\n📐 <b>KPIs y objetivos</b>")
        lines += kpi_lines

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
