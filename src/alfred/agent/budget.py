"""Presupuesto mensual del LLM: registra el gasto estimado y avisa al cruzar umbrales.

Es una estimación hecha con los tokens que devuelve el proveedor y la tabla de precios de
`llm/pricing.py`; la factura real está en Google Cloud.
"""

import json
import logging
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional
from zoneinfo import ZoneInfo

from alfred.agent.prompt import MESES
from alfred.llm.pricing import estimate_cost
from alfred.llm.types import Usage
from alfred.memory.db import get_json_state, set_state
from alfred.memory.usage import UsageSummary, get_usage_summary, record_llm_usage

logger = logging.getLogger("alfred.agent.budget")

BUDGET_THRESHOLDS = (50, 80, 100)  # Porcentajes del presupuesto que disparan un aviso
BUDGET_STATE_KEY = "budget_alert"
REPORT_TOP_TASKS = 6

Notifier = Callable[[str], Awaitable[None]]


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Inicio del mes de `now` y del siguiente, en la misma zona horaria."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        return start, start.replace(year=start.year + 1, month=1)
    return start, start.replace(month=start.month + 1)


def project_month_cost(cost: float, now: datetime, since: Optional[datetime] = None) -> float:
    """Proyecta el gasto a fin de mes al ritmo observado desde `since` (o desde el día 1)."""
    month_start, month_end = month_bounds(now)
    start = max(since or month_start, month_start)
    elapsed = (now - start).total_seconds()
    remaining = (month_end - now).total_seconds()
    if elapsed < 3600:
        return cost
    return cost + cost / elapsed * remaining


def _usd(value: float) -> str:
    return f"{value:.2f} $".replace(".", ",")


def _millions(tokens: int) -> str:
    return f"{tokens / 1_000_000:.1f} M".replace(".", ",")


class BudgetMonitor:
    """Registra el consumo de cada petición y avisa al usuario al cruzar los umbrales."""

    def __init__(
        self,
        db_path: Path,
        tz: ZoneInfo,
        monthly_budget_usd: float,
        notifier: Optional[Notifier] = None,
    ) -> None:
        self.db_path = db_path
        self.tz = tz
        self.monthly_budget_usd = monthly_budget_usd
        self.notifier = notifier
        self._cached_month: Optional[str] = None
        self._cached_cost: float = 0.0
        self._cached_alerted: int = 0

    async def track(self, model: str, task: str, usage: Usage) -> float:
        """Registra una petición y comprueba el presupuesto. Devuelve su coste estimado."""
        cost = estimate_cost(model, usage)
        await record_llm_usage(
            self.db_path,
            model=model,
            task=task,
            prompt_tokens=usage.prompt_tokens,
            cached_tokens=usage.cached_tokens,
            output_tokens=usage.completion_tokens + usage.thoughts_tokens,
            cost_usd=cost,
        )
        logger.info(
            "Uso LLM (%s, %s): entrada %d (caché %d), salida %d (pensamiento %d), ~%.4f $",
            model,
            task,
            usage.prompt_tokens,
            usage.cached_tokens,
            usage.completion_tokens,
            usage.thoughts_tokens,
            cost,
        )
        await self._check_thresholds(cost)
        return cost

    async def month_summary(self, now: Optional[datetime] = None) -> UsageSummary:
        current = now or datetime.now(self.tz)
        return await get_usage_summary(self.db_path, month_bounds(current)[0])

    async def _check_thresholds(self, added_cost: float = 0.0) -> None:
        if self.monthly_budget_usd <= 0 or not self.notifier:
            return
        now = datetime.now(self.tz)
        month_key = f"{now:%Y-%m}"
        summary: Optional[UsageSummary] = None
        if self._cached_month != month_key:
            summary = await self.month_summary(now)
            state: Dict[str, Any] = await get_json_state(self.db_path, BUDGET_STATE_KEY, {})
            self._cached_month = month_key
            self._cached_cost = summary.cost_usd
            self._cached_alerted = state.get("level", 0) if state.get("month") == month_key else 0
        else:
            self._cached_cost += added_cost

        percent = self._cached_cost / self.monthly_budget_usd * 100
        crossed = max((t for t in BUDGET_THRESHOLDS if percent >= t), default=0)
        if crossed <= self._cached_alerted:
            return
        if summary is None:
            summary = await self.month_summary(now)
            self._cached_cost = summary.cost_usd
        await self.notifier(self.alert_text(summary, crossed, now))
        await set_state(
            self.db_path, BUDGET_STATE_KEY, json.dumps({"month": month_key, "level": crossed})
        )
        self._cached_alerted = crossed

    def alert_text(self, summary: UsageSummary, threshold: int, now: datetime) -> str:
        projection = project_month_cost(summary.cost_usd, now, summary.first_at)
        head = (
            "🚨 <b>Has alcanzado el presupuesto mensual de Gemini</b>"
            if threshold >= 100
            else f"💰 <b>Gasto de Gemini: {threshold} % del presupuesto</b>"
        )
        return (
            f"{head}\n"
            f"Llevas {_usd(summary.cost_usd)} de {_usd(self.monthly_budget_usd)} en "
            f"{MESES[now.month - 1]}. Previsión a fin de mes: {_usd(projection)}.\n"
            "Detalle con /consumo."
        )

    async def usage_report(self, now: Optional[datetime] = None) -> str:
        """Informe HTML del consumo del mes para el comando /consumo."""
        current = now or datetime.now(self.tz)
        summary = await self.month_summary(current)
        month = MESES[current.month - 1]
        if not summary.requests:
            return f"💰 <b>Consumo de Gemini — {month}</b>\nTodavía no hay peticiones registradas."

        lines = [f"💰 <b>Consumo de Gemini — {month}</b>"]
        spent = f"• Gasto estimado: <b>{_usd(summary.cost_usd)}</b>"
        if self.monthly_budget_usd > 0:
            percent = summary.cost_usd / self.monthly_budget_usd * 100
            spent += f" de {_usd(self.monthly_budget_usd)} ({percent:.0f} %)"
        lines.append(spent)
        projection = project_month_cost(summary.cost_usd, current, summary.first_at)
        lines.append(f"• Previsión a fin de mes: {_usd(projection)}")
        cached_share = (
            summary.cached_tokens * 100 // summary.prompt_tokens if summary.prompt_tokens else 0
        )
        lines.append(
            f"• Peticiones: {summary.requests} · entrada: {_millions(summary.prompt_tokens)} "
            f"tokens ({cached_share} % desde caché) · salida: {_millions(summary.output_tokens)}"
        )

        lines.append("\n<b>Por tarea</b>")
        tasks = sorted(summary.by_task.items(), key=lambda kv: kv[1].cost_usd, reverse=True)
        for task, usage in tasks[:REPORT_TOP_TASKS]:
            lines.append(f"• {escape(task)}: {_usd(usage.cost_usd)} ({usage.requests})")
        rest = tasks[REPORT_TOP_TASKS:]
        if rest:
            cost = sum(u.cost_usd for _, u in rest)
            requests = sum(u.requests for _, u in rest)
            lines.append(f"• Otras: {_usd(cost)} ({requests})")

        month_start = month_bounds(current)[0]
        if summary.first_at and summary.first_at.astimezone(self.tz).date() > month_start.date():
            lines.append(f"\n<i>Datos desde el {summary.first_at.astimezone(self.tz):%d/%m}.</i>")
        lines.append(
            "<i>Estimación de Alfred con la tabla de precios de Gemini; "
            "la factura real está en Google Cloud.</i>"
        )
        return "\n".join(lines)
