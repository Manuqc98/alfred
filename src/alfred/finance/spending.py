"""Gastos del mes para la Revisión Semanal del domingo, leídos de Folio sin LLM.

`ledger_spending` (solo lectura) da totales por categoría y divisa, sin traspasos internos ni
movimientos sueltos. El bloque se renderiza en código, no entra en el prompt de los focos ni se
guarda en el historial (allí queda `SPENDING_HISTORY_NOTE`): las cifras no llegan a Gemini.
"""

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Tuple

from alfred.finance.ibkr_report import as_float, format_money, format_pct
from alfred.finance.update import folio_json

logger = logging.getLogger("alfred.finance.spending")

SPENDING_TOOL = "ledger_spending"
# Lo que queda en el historial en lugar del bloque: las cifras no llegan a Gemini en otro turno
SPENDING_HISTORY_NOTE = (
    "💳 (Los gastos del mes se enviaron al usuario y no se guardan en el historial; si pregunta "
    "por ellos, consulta `ledger_spending`.)"
)
TOP_CATEGORIES = 5
_MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
_CATEGORY_LABELS = {"uncategorized": "Sin categoría"}
_MARKDOWN = re.compile(r"[*_`~\[\]<>#|]+")


@dataclass(frozen=True)
class SpendingReport:
    """Gasto de un periodo: total por divisa (importe, movimientos) y categorías ordenadas."""

    totals: Dict[str, Tuple[float, int]]
    categories: List[Tuple[str, str, float]]  # (categoría, divisa, importe), de mayor a menor
    truncated: bool = False


def month_ranges(today: date) -> Tuple[Tuple[date, date], Tuple[date, date]]:
    """Del día 1 a hoy, y el mismo tramo del mes anterior (recortado a su último día)."""
    current = (today.replace(day=1), today)
    year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    last = calendar.monthrange(year, month)[1]
    previous = (date(year, month, 1), date(year, month, min(today.day, last)))
    return current, previous


def parse_spending(report: Mapping[str, Any]) -> SpendingReport:
    """Convierte la respuesta de `ledger_spending` ignorando filas incompletas."""
    totals: Dict[str, Tuple[float, int]] = {}
    for row in report.get("totalsByCurrency") or []:
        if isinstance(row, Mapping) and row.get("currency"):
            count = int(as_float(row.get("transactionCount")))
            totals[str(row["currency"])] = (as_float(row.get("totalSpent")), count)
    categories: List[Tuple[str, str, float]] = []
    for row in report.get("categories") or []:
        if isinstance(row, Mapping) and row.get("currency"):
            name = str(row.get("category") or "uncategorized")
            categories.append((name, str(row["currency"]), as_float(row.get("totalSpent"))))
    categories.sort(key=lambda item: item[2], reverse=True)
    return SpendingReport(totals, categories, bool(report.get("truncated")))


def category_label(name: str) -> str:
    """`groceries` → «Groceries»; `uncategorized` → «Sin categoría». Sin marcas de Markdown."""
    label = _CATEGORY_LABELS.get(name.strip().lower())
    if label:
        return label
    clean = " ".join(_MARKDOWN.sub(" ", name.replace("_", " ").replace(":", " · ")).split())
    return (clean[:1].upper() + clean[1:])[:40] or "Sin categoría"


def format_spending_section(
    current: SpendingReport, previous: Optional[SpendingReport], today: date
) -> str:
    """Bloque Markdown de la revisión: total del mes, comparación y categorías principales."""
    month = _MONTHS[today.month - 1]
    header = f"💳 **Gastos de {month}** (del 1 al {today.day})"
    if not current.totals:
        return f"{header}\n- Sin gastos registrados en Folio este mes."
    lines = [header]
    _, (prev_start, prev_end) = month_ranges(today)
    prev_month = _MONTHS[prev_start.month - 1]
    for currency, (amount, count) in sorted(current.totals.items(), key=lambda i: -i[1][0]):
        line = f"- Total: **{format_money(amount, currency)}** en {count} movimientos"
        before = previous.totals.get(currency) if previous else None
        if before and before[0] > 0:
            change = (amount - before[0]) / before[0] * 100
            line += (
                f" ({format_pct(change)} frente al 1–{prev_end.day} de {prev_month}: "
                f"{format_money(before[0], currency)})"
            )
        lines.append(line)
    top = current.categories[:TOP_CATEGORIES]
    if top:
        lines.append("- Principales categorías:")
        lines += [
            f"  - {category_label(name)}: {format_money(amount, currency)}"
            for name, currency, amount in top
        ]
    if current.truncated:
        lines.append("- ⚠️ Folio recortó la lista de categorías.")
    return "\n".join(lines)


async def monthly_spending_section(mcp_manager: Any, today: date) -> Optional[str]:
    """Bloque de gastos del mes; None si Folio no responde (la revisión sale sin él)."""
    if not mcp_manager:
        return None
    (cur_from, cur_to), (prev_from, prev_to) = month_ranges(today)
    try:
        current = parse_spending(
            await folio_json(
                mcp_manager,
                SPENDING_TOOL,
                {"from": cur_from.isoformat(), "to": cur_to.isoformat()},
            )
        )
    except Exception as err:
        logger.info("Gastos del mes: Folio no respondió (%s).", type(err).__name__)
        return None
    previous: Optional[SpendingReport] = None
    try:
        previous = parse_spending(
            await folio_json(
                mcp_manager,
                SPENDING_TOOL,
                {"from": prev_from.isoformat(), "to": prev_to.isoformat()},
            )
        )
    except Exception as err:
        logger.info("Gastos del mes anterior: Folio no respondió (%s).", type(err).__name__)
    return format_spending_section(current, previous, today)
