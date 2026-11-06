"""Tests del contador de consumo del LLM, la estimación de coste y los avisos de presupuesto."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.agent.budget import BudgetMonitor, month_bounds, project_month_cost
from alfred.llm.pricing import DEFAULT_PRICE, MODEL_PRICES, estimate_cost
from alfred.llm.types import Usage
from alfred.memory.db import init_db
from alfred.memory.usage import get_usage_summary, record_llm_usage

TZ = ZoneInfo("Europe/Madrid")


@pytest.fixture
async def db(tmp_path):
    path = tmp_path / "usage.db"
    await init_db(path)
    return path


def test_estimate_cost_bills_cache_and_thinking():
    usage = Usage(prompt_tokens=1_000_000, cached_tokens=400_000, completion_tokens=100_000)
    usage.thoughts_tokens = 100_000
    # 600k frescos a 0,30 + 400k en caché a 0,03 + 200k de salida a 2,50
    assert estimate_cost("gemini-3.5-flash-lite", usage) == pytest.approx(0.18 + 0.012 + 0.5)
    # Un modelo desconocido se estima por lo alto
    assert DEFAULT_PRICE.input == max(p.input for p in MODEL_PRICES.values())
    assert estimate_cost("modelo-nuevo", usage) > estimate_cost("gemini-3.5-flash-lite", usage)


def test_month_bounds_and_projection():
    start, end = month_bounds(datetime(2026, 12, 16, 0, 0, tzinfo=TZ))
    assert start == datetime(2026, 12, 1, tzinfo=TZ) and end == datetime(2027, 1, 1, tzinfo=TZ)
    # Medio mes transcurrido (15 de 30 días): se proyecta el doble
    assert project_month_cost(1.0, datetime(2026, 11, 16, 0, 0, tzinfo=TZ)) == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_usage_summary_groups_by_task_and_month(db):
    await record_llm_usage(
        db,
        model="m",
        task="Conversación",
        prompt_tokens=100,
        cached_tokens=40,
        output_tokens=10,
        cost_usd=0.5,
        at=datetime(2026, 10, 31, 23, 0, tzinfo=TZ),
    )
    for task, cost in (("Conversación", 1.0), ("Heartbeat", 0.25), ("Conversación", 0.5)):
        await record_llm_usage(
            db,
            model="m",
            task=task,
            prompt_tokens=100,
            cached_tokens=40,
            output_tokens=10,
            cost_usd=cost,
            at=datetime(2026, 11, 3, 10, 0, tzinfo=TZ),
        )

    summary = await get_usage_summary(db, datetime(2026, 11, 1, tzinfo=TZ))

    assert summary.requests == 3 and summary.cost_usd == pytest.approx(1.75)
    assert summary.by_task["Conversación"].requests == 2
    assert summary.cached_tokens == 120


@pytest.mark.asyncio
async def test_budget_alerts_once_per_threshold_and_month(db):
    notifier = AsyncMock()
    monitor = BudgetMonitor(db, TZ, monthly_budget_usd=1.0, notifier=notifier)
    usage = Usage(prompt_tokens=1_000_000)  # 0,30 $ en gemini-3.5-flash-lite

    await monitor.track("gemini-3.5-flash-lite", "Conversación", usage)
    notifier.assert_not_awaited()

    await monitor.track("gemini-3.5-flash-lite", "Conversación", usage)  # 0,60 $ → 50 %
    assert "50 %" in notifier.await_args.args[0]

    await monitor.track("gemini-3.5-flash-lite", "Conversación", Usage(prompt_tokens=10))
    assert notifier.await_count == 1  # Sin cruzar otro umbral no se repite

    await monitor.track("gemini-3.5-flash-lite", "Heartbeat", usage)  # 0,90 $ → 80 %
    await monitor.track("gemini-3.5-flash-lite", "Heartbeat", usage)  # 1,20 $ → 100 %
    assert notifier.await_count == 3
    assert "Has alcanzado el presupuesto" in notifier.await_args.args[0]


@pytest.mark.asyncio
async def test_budget_without_notifier_or_budget_does_not_alert(db):
    monitor = BudgetMonitor(db, TZ, monthly_budget_usd=0)
    monitor.notifier = AsyncMock()
    await monitor.track("gemini-3.5-flash-lite", "x", Usage(prompt_tokens=10_000_000))
    monitor.notifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_usage_report(db):
    monitor = BudgetMonitor(db, TZ, monthly_budget_usd=10)
    now = datetime(2026, 11, 20, 12, 0, tzinfo=TZ)
    assert "Todavía no hay peticiones" in await monitor.usage_report(now)

    await record_llm_usage(
        db,
        model="m",
        task="Conversación <b>",
        prompt_tokens=2_000_000,
        cached_tokens=500_000,
        output_tokens=100_000,
        cost_usd=2.5,
        at=datetime(2026, 11, 10, 9, 0, tzinfo=TZ),
    )
    report = await monitor.usage_report(now)

    assert "noviembre" in report
    assert "2,50 $</b> de 10,00 $ (25 %)" in report
    assert "25 % desde caché" in report
    assert "Conversación &lt;b&gt;" in report  # Los títulos de tareas se escapan
    assert "Datos desde el 10/11" in report


@pytest.mark.asyncio
async def test_usage_command_replies_with_report():
    from alfred.gateway.handlers import usage_command

    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.budget.usage_report = AsyncMock(return_value="💰 informe")
    context = MagicMock()
    context.bot_data = {"orchestrator": orchestrator}

    await usage_command(update, context)

    assert update.effective_message.reply_text.await_args.args[0] == "💰 informe"
