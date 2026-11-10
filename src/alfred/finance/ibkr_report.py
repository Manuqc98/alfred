"""Informe de rentabilidad de Interactive Brokers a partir del extracto Flex (CSV).

`broker_sync` (segundo-cerebro) descarga el extracto Flex oficial en la carpeta de extractos
del vault. La base de datos de finanzas no guarda el coste de compra, pero la sección de
posiciones abiertas del extracto sí (`CostBasisMoney`, `FifoPnlUnrealized`), así que la
rentabilidad se calcula aquí, sin LLM: las cifras salen exactas.
"""

import csv
from dataclasses import dataclass, field
from datetime import date, datetime
from html import escape
from pathlib import Path
from typing import Dict, List, Optional

FLEX_STATEMENT_FILE = "IBKR_FlexStatement_Live.csv"
TOP_POSITIONS = 3


@dataclass
class IbkrPosition:
    symbol: str
    description: str
    currency: str
    value_base: float
    cost_base: float
    pnl_base: float
    return_pct: Optional[float]  # En la divisa del activo: no incluye el efecto del tipo de cambio


@dataclass
class IbkrReport:
    report_date: Optional[date]
    base_currency: str
    positions: List[IbkrPosition] = field(default_factory=list)

    @property
    def total_value(self) -> float:
        return sum(p.value_base for p in self.positions)

    @property
    def total_cost(self) -> float:
        return sum(p.cost_base for p in self.positions)

    @property
    def total_pnl(self) -> float:
        return sum(p.pnl_base for p in self.positions)


def _float(value: str) -> float:
    try:
        return float(value) if value not in ("", None) else 0.0
    except ValueError:
        return 0.0


def _sections(path: Path) -> List[List[Dict[str, str]]]:
    """El CSV de Flex encadena secciones, cada una con su propia fila de cabecera."""
    sections: List[List[Dict[str, str]]] = []
    header: Optional[List[str]] = None
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.reader(handle):
            if not row:
                continue
            if row[0] == "ClientAccountID":
                header = row
                sections.append([])
            elif header:
                sections[-1].append(dict(zip(header, row)))
    return sections


def parse_flex_positions(path: Path) -> IbkrReport:
    """Lee las posiciones abiertas (nivel resumen) del extracto Flex en CSV."""
    rows = next(
        (s for s in _sections(path) if s and {"CostBasisMoney", "FifoPnlUnrealized"} <= set(s[0])),
        None,
    )
    if rows is None:
        raise ValueError(
            "El extracto Flex no trae la sección de posiciones abiertas con coste y P&L "
            "(CostBasisMoney, FifoPnlUnrealized)."
        )

    positions: List[IbkrPosition] = []
    base_currency = "EUR"
    report_date: Optional[date] = None
    for row in rows:
        if row.get("LevelOfDetail", "SUMMARY").upper() != "SUMMARY" or not _float(
            row.get("Quantity", "")
        ):
            continue
        fx = _float(row.get("FXRateToBase", "")) or 1.0
        if fx == 1.0:
            base_currency = row.get("CurrencyPrimary") or base_currency
        cost = _float(row.get("CostBasisMoney", ""))
        pnl = _float(row.get("FifoPnlUnrealized", ""))
        positions.append(
            IbkrPosition(
                symbol=row.get("Symbol", "?"),
                description=row.get("Description", ""),
                currency=row.get("CurrencyPrimary", ""),
                value_base=_float(row.get("PositionValue", "")) * fx,
                cost_base=cost * fx,
                pnl_base=pnl * fx,
                return_pct=pnl / cost * 100 if cost else None,
            )
        )
        if row.get("ReportDate"):
            report_date = datetime.strptime(row["ReportDate"], "%Y%m%d").date()
    return IbkrReport(report_date=report_date, base_currency=base_currency, positions=positions)


def _number(value: float, decimals: int = 2) -> str:
    return f"{value:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def format_money(value: float, currency: str, signed: bool = False) -> str:
    symbol = "€" if currency == "EUR" else currency
    sign = "+" if signed and value > 0 else ("−" if value < 0 else "")
    return f"{sign}{_number(abs(value))} {symbol}"


def format_pct(value: Optional[float]) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ("−" if value < 0 else "")
    return f"{sign}{_number(abs(value), 1)} %"


def format_ibkr_report(report: IbkrReport, sync_error: Optional[str] = None) -> str:
    """Informe HTML para Telegram: totales, más ganan, más pierden y rentabilidad por activo."""
    cur = report.base_currency
    when = f"{report.report_date:%d/%m/%Y}" if report.report_date else "fecha desconocida"
    lines = ["📈 <b>Interactive Brokers · informe semanal</b>"]
    if sync_error:
        lines.append(
            f"⚠️ No se pudo sincronizar con IBKR ({escape(sync_error[:200])}). "
            f"Datos del último extracto, del {when}."
        )
    lines.append(
        f"<i>Posiciones al cierre del {when}. Rentabilidad en la divisa de cada activo.</i>"
    )
    if not report.positions:
        lines.append("\nNo hay posiciones abiertas.")
        return "\n".join(lines)

    total_pct = report.total_pnl / report.total_cost * 100 if report.total_cost else None
    lines.append(
        f"\n💼 Valor: <b>{format_money(report.total_value, cur)}</b> · Coste: {format_money(report.total_cost, cur)}"
        f"\nLatente: <b>{format_money(report.total_pnl, cur, signed=True)} ({format_pct(total_pct)})</b>"
    )

    ranked = sorted(
        (p for p in report.positions if p.return_pct is not None),
        key=lambda p: p.return_pct or 0.0,
        reverse=True,
    )
    winners = [p for p in ranked if p.pnl_base > 0][:TOP_POSITIONS]
    losers = [p for p in reversed(ranked) if p.pnl_base < 0][:TOP_POSITIONS]

    lines.append("\n🟢 <b>Las que más ganan</b>")
    lines += [
        f"{i}. <b>{escape(p.symbol)}</b> · {format_pct(p.return_pct)} ({format_money(p.pnl_base, cur, signed=True)})"
        for i, p in enumerate(winners, 1)
    ] or ["Ninguna posición en positivo."]
    lines.append("\n🔴 <b>Las que más pierden</b>")
    lines += [
        f"{i}. <b>{escape(p.symbol)}</b> · {format_pct(p.return_pct)} ({format_money(p.pnl_base, cur, signed=True)})"
        for i, p in enumerate(losers, 1)
    ] or ["Ninguna posición en pérdidas. 🎉"]

    lines.append("\n📊 <b>Rentabilidad por activo</b>")
    for p in sorted(report.positions, key=lambda p: p.return_pct or 0.0, reverse=True):
        name = f" ({escape(p.description[:28])})" if p.description else ""
        lines.append(
            f"• <b>{escape(p.symbol)}</b>{name} · {format_money(p.value_base, cur)} · {format_pct(p.return_pct)}"
        )
    return "\n".join(lines)
