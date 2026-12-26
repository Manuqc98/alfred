"""Informe semanal de la cartera de inversión a partir de Folio (solo lectura, sin LLM).

Folio (ADR-028/029) es la única fuente financiera: `ledger_positions` da las posiciones valoradas
al último precio conocido y `ledger_net_worth` el desglose diario por proveedor (posiciones,
efectivo o margen y neto). Folio no guarda el coste de compra, así que el informe muestra valor,
peso y variación semanal, no la rentabilidad latente.
"""

import math
from datetime import date, timedelta
from html import escape
from typing import Any, Dict, List, Mapping, Optional, Sequence

from alfred.gateway.formatting import spanish_number

FOLIO_PROVIDER_LABELS: Dict[str, str] = {
    "ing": "ING",
    "kutxabank": "Kutxabank",
    "trade_republic": "Trade Republic",
    "ibkr": "IBKR",
    "n26": "N26",
    "cash": "Efectivo",
}
# Proveedores con cartera de valores: su línea sale en el informe aunque esté a cero
INVESTMENT_PROVIDERS = ("ibkr", "trade_republic")
WEEK_DAYS = 7


def folio_provider_label(provider: str) -> str:
    """Nombre legible del proveedor de Folio (`trade_republic` → «Trade Republic»)."""
    return FOLIO_PROVIDER_LABELS.get(provider, provider.replace("_", " ").title())


def format_money(value: float, currency: str, signed: bool = False) -> str:
    symbol = "€" if currency == "EUR" else escape(currency)
    sign = "+" if signed and value > 0 else ("−" if value < 0 else "")
    return f"{sign}{spanish_number(abs(value), 2)} {symbol}"


def format_pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ("−" if value < 0 else "")
    return f"{sign}{spanish_number(abs(value), 1)} %"


def as_float(value: Any) -> float:
    """Número finito de un campo JSON de Folio; 0.0 si falta, no es numérico o es NaN/infinito."""
    try:
        number = float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def parse_day(raw: Any) -> Optional[date]:
    """`YYYY-MM-DD` → `date`; None si falta o no es una fecha válida."""
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


def format_day(raw: Any) -> str:
    """`YYYY-MM-DD` → `DD/MM/YYYY`; «fecha desconocida» si no es una fecha."""
    try:
        return f"{date.fromisoformat(str(raw)):%d/%m/%Y}"
    except ValueError:
        return "fecha desconocida"


def net_worth_days(report: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Días de `ledger_net_worth` con fecha válida, del más reciente al más antiguo."""
    days = [d for d in report.get("days") or [] if isinstance(d, Mapping)]
    valid = []
    for day in days:
        try:
            date.fromisoformat(str(day.get("date")))
        except ValueError:
            continue
        valid.append(day)
    return sorted(valid, key=lambda d: str(d.get("date")), reverse=True)


def provider_rows(day: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    """`byProvider` de un día indexado por proveedor."""
    return {
        str(row.get("provider")): row
        for row in day.get("byProvider") or []
        if isinstance(row, Mapping) and row.get("provider")
    }


def _week_before(days: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """El día más reciente con al menos una semana de antigüedad respecto al último."""
    latest = date.fromisoformat(str(days[0]["date"]))
    try:
        limit = latest - timedelta(days=WEEK_DAYS)
    except OverflowError:  # Fecha anterior a 0001-01-08: no puede haber semana previa
        return None
    return next((d for d in days if date.fromisoformat(str(d["date"])) <= limit), None)


def _provider_lines(net_worth: Mapping[str, Any], currency: str) -> List[str]:
    days = net_worth_days(net_worth)
    if not days:
        return []
    latest = provider_rows(days[0])
    previous_day = _week_before(days)
    previous = provider_rows(previous_day) if previous_day else {}
    lines = [f"\n🏦 <b>Por proveedor</b> (al {format_day(days[0].get('date'))})"]
    for provider in INVESTMENT_PROVIDERS:
        row = latest.get(provider, {})
        cash = as_float(row.get("cashEur"))
        cash_label = "margen" if cash < 0 else "efectivo"
        line = (
            f"• {escape(folio_provider_label(provider))}: posiciones "
            f"{format_money(as_float(row.get('positionsEur')), currency)} · {cash_label} "
            f"{format_money(cash, currency)} · neto "
            f"<b>{format_money(as_float(row.get('netWorthEur')), currency)}</b>"
        )
        if provider in previous:
            delta = as_float(row.get("netWorthEur")) - as_float(
                previous[provider].get("netWorthEur")
            )
            line += f" ({format_money(delta, currency, signed=True)} en la semana)"
        lines.append(line)
    return lines


def _portfolio_day(
    positions: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    net_worth: Optional[Mapping[str, Any]],
) -> Optional[date]:
    """Fecha real de la cartera: `asOf` de Folio, si no el `priceDate` más reciente de las
    posiciones abiertas y, si tampoco, el último día de `ledger_net_worth`."""
    as_of = parse_day(positions.get("asOf"))
    if as_of:
        return as_of
    price_days = [d for d in (parse_day(p.get("priceDate")) for p in rows) if d]
    if price_days:
        return max(price_days)
    days = net_worth_days(net_worth) if net_worth else []
    return parse_day(days[0].get("date")) if days else None


def format_ibkr_report(
    positions: Mapping[str, Any], net_worth: Optional[Mapping[str, Any]] = None
) -> str:
    """Informe HTML para Telegram con la cartera de Folio: valor, peso por activo y proveedores."""
    currency = str(positions.get("baseCurrency") or "EUR")
    rows = [
        p
        for p in positions.get("positions") or []
        if isinstance(p, Mapping) and as_float(p.get("quantity"))
    ]
    day = _portfolio_day(positions, rows, net_worth)
    when = f" al {day:%d/%m/%Y}" if day else ""
    lines = [
        "📈 <b>Cartera de inversión · informe semanal</b>",
        f"<i>Datos de Folio (solo lectura){when}, valorados al último precio conocido.</i>",
    ]
    if not rows:
        lines.append("\nNo hay posiciones abiertas.")
    else:
        total = as_float(positions.get("totalMarketValueBase")) or sum(
            as_float(p.get("marketValueBase")) for p in rows
        )
        lines.append(
            f"\n💼 Valor de mercado: <b>{format_money(total, currency)}</b> · "
            f"{len(rows)} posiciones"
        )
        lines.append("\n📊 <b>Posiciones</b>")
        for p in sorted(rows, key=lambda r: as_float(r.get("marketValueBase")), reverse=True):
            name = str(p.get("name") or "")
            label = f" ({escape(name[:28])})" if name else ""
            symbol = escape(str(p.get("symbol") or "?"))
            if p.get("marketValueBase") is None:
                lines.append(f"• <b>{symbol}</b>{label} · sin precio conocido")
                continue
            value = as_float(p.get("marketValueBase"))
            weight = value / total * 100 if total else None
            lines.append(
                f"• <b>{symbol}</b>{label} · {format_money(value, currency)} · "
                f"{format_pct(weight).lstrip('+')} del total"
            )
    if net_worth:
        lines += _provider_lines(net_worth, currency)
    if positions.get("truncated"):
        lines.append("\n<i>Folio recortó la lista de posiciones por tamaño.</i>")
    return "\n".join(lines)
