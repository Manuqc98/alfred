"""Tests de los gastos del mes de Folio en la Revisión Semanal (sin LLM para las cifras)."""

from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.config import Settings
from alfred.finance.spending import (
    category_label,
    format_spending_section,
    month_ranges,
    monthly_spending_section,
    parse_spending,
)
from alfred.memory.db import init_db
from alfred.proactivity.engine import ProactivityEngine

TZ = ZoneInfo("Europe/Madrid")


def _report(total: float, count: int, categories):
    return {
        "from": "2026-12-01",
        "to": "2026-12-20",
        "totalsByCurrency": [{"currency": "EUR", "transactionCount": count, "totalSpent": total}],
        "categories": [
            {"category": name, "currency": "EUR", "transactionCount": 1, "totalSpent": amount}
            for name, amount in categories
        ],
        "truncated": False,
    }


CURRENT = _report(
    850.5,
    42,
    [
        ("groceries", 300),
        ("uncategorized", 250.5),
        ("restaurants", 120),
        ("transport", 80),
        ("health", 60),
        ("gym", 40),
    ],
)
PREVIOUS = _report(700, 35, [("groceries", 280)])


def test_month_ranges_compare_the_same_stretch_of_the_previous_month():
    assert month_ranges(date(2026, 12, 20)) == (
        (date(2026, 12, 1), date(2026, 12, 20)),
        (date(2026, 11, 1), date(2026, 11, 20)),
    )
    assert month_ranges(date(2027, 1, 10))[1] == (date(2026, 12, 1), date(2026, 12, 10))
    assert month_ranges(date(2027, 3, 31))[1] == (date(2027, 2, 1), date(2027, 2, 28))


def test_section_shows_total_change_and_top_categories():
    text = format_spending_section(
        parse_spending(CURRENT), parse_spending(PREVIOUS), date(2026, 12, 20)
    )
    lines = text.splitlines()
    assert lines[0] == "💳 **Gastos de diciembre** (del 1 al 20)"
    assert lines[1] == (
        "- Total: **850,50 €** en 42 movimientos (+21,5 % frente al 1–20 de noviembre: 700,00 €)"
    )
    assert lines[3] == "  - Groceries: 300,00 €"
    assert "  - Sin categoría: 250,50 €" in lines
    assert len([line for line in lines if line.startswith("  - ")]) == 5  # gym queda fuera


def test_section_without_spending_or_previous_month():
    empty = parse_spending({"totalsByCurrency": [], "categories": []})
    assert "Sin gastos registrados" in format_spending_section(empty, None, date(2026, 12, 3))
    text = format_spending_section(parse_spending(CURRENT), None, date(2026, 12, 20))
    assert "frente al" not in text


def test_category_labels_carry_no_markdown():
    assert category_label("uncategorized") == "Sin categoría"
    assert category_label("food_*delivery*") == "Food delivery"
    assert category_label("Expenses:Home") == "Expenses · Home"


async def test_section_needs_the_current_month_but_not_the_previous():
    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=True)
    mcp.call_json = AsyncMock(side_effect=[CURRENT, RuntimeError("caído")])
    text = await monthly_spending_section(mcp, date(2026, 12, 20))
    assert text and "850,50 €" in text and "frente al" not in text
    assert mcp.call_json.await_args_list[0].args == (
        "ledger_spending",
        {"from": "2026-12-01", "to": "2026-12-20"},
    )
    mcp.call_json = AsyncMock(side_effect=RuntimeError("caído"))
    assert await monthly_spending_section(mcp, date(2026, 12, 20)) is None
    assert await monthly_spending_section(None, date(2026, 12, 20)) is None


@pytest.fixture
async def settings(tmp_path):
    s = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123456789,
        database_path=tmp_path / "t.db",
        vault_path=tmp_path / "vault",
    )
    await init_db(s.database_path)
    return s


async def test_weekly_review_adds_spending_outside_the_llm_prompt(settings):
    app = MagicMock()
    orchestrator = MagicMock()
    orchestrator.collect_tool_results = AsyncMock(return_value=[])
    orchestrator.external_block = MagicMock(side_effect=lambda source, text: text)
    orchestrator.run_background_task = AsyncMock(return_value="1. Uno.\n2. Dos.\n3. Tres.")
    orchestrator.record_proactive_message = AsyncMock()
    mcp = MagicMock()
    mcp.has_tool = MagicMock(side_effect=lambda name: name == "ledger_spending")
    mcp.call_json = AsyncMock(side_effect=[CURRENT, PREVIOUS])
    app.bot_data = {"orchestrator": orchestrator, "mcp_manager": mcp, "alfred_tone": "jarvis"}
    engine = ProactivityEngine(app, settings)

    text = await engine.generate_weekly_review(None, now=datetime(2026, 12, 20, 19, 0, tzinfo=TZ))

    assert text and "💳 **Gastos de diciembre**" in text
    assert text.index("💳") < text.index("🎯 **Focos")
    prompt = orchestrator.run_background_task.await_args.args[0]
    assert "850" not in prompt and "Gastos" not in prompt


async def test_spending_is_sent_but_not_kept_in_the_history(settings):
    from alfred.finance.spending import SPENDING_HISTORY_NOTE
    from alfred.memory.schedules import list_jobs

    app = MagicMock()
    app.bot = MagicMock()
    app.bot.send_message = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.collect_tool_results = AsyncMock(return_value=[])
    orchestrator.external_block = MagicMock(side_effect=lambda source, text: text)
    orchestrator.run_background_task = AsyncMock(return_value="1. Uno.\n2. Dos.\n3. Tres.")
    orchestrator.record_proactive_message = AsyncMock()
    mcp = MagicMock()
    mcp.has_tool = MagicMock(side_effect=lambda name: name == "ledger_spending")
    mcp.call_json = AsyncMock(side_effect=[CURRENT, PREVIOUS, CURRENT, PREVIOUS])
    app.bot_data = {
        "orchestrator": orchestrator,
        "mcp_manager": mcp,
        "alfred_tone": "jarvis",
        "allowed_user_id": 123456789,
        "is_sleeping": False,
    }
    engine = ProactivityEngine(app, settings)

    # Llamada directa con sesión: el texto devuelto lleva los gastos; el historial, no
    text = await engine.generate_weekly_review(
        "123456789", now=datetime(2026, 12, 20, 19, tzinfo=TZ)
    )
    assert text and "850,50 €" in text
    recorded = orchestrator.record_proactive_message.await_args.args[2]
    assert "850" not in recorded and "Groceries" not in recorded
    assert recorded.endswith(SPENDING_HISTORY_NOTE) and "🎯 **Focos" in recorded

    # Tarea de sistema del domingo: Telegram recibe los gastos y el historial no
    orchestrator.record_proactive_message.reset_mock()
    await engine._seed_system_jobs()
    job = next(
        j for j in await list_jobs(settings.database_path) if j.system_key == "weekly_review"
    )
    await engine._run_job(job.id)
    sent = " ".join(c.kwargs["text"] for c in app.bot.send_message.await_args_list)
    assert "850,50 €" in sent
    recorded = orchestrator.record_proactive_message.await_args.args[2]
    assert "850" not in recorded and recorded.endswith(SPENDING_HISTORY_NOTE)


async def test_history_has_no_note_when_folio_is_down(settings):
    app = MagicMock()
    orchestrator = MagicMock()
    orchestrator.collect_tool_results = AsyncMock(return_value=[])
    orchestrator.external_block = MagicMock(side_effect=lambda source, text: text)
    orchestrator.run_background_task = AsyncMock(return_value="1. Uno.")
    orchestrator.record_proactive_message = AsyncMock()
    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=True)
    mcp.call_json = AsyncMock(side_effect=RuntimeError("caído"))
    mcp.call_tool = AsyncMock()
    app.bot_data = {"orchestrator": orchestrator, "mcp_manager": mcp, "alfred_tone": "jarvis"}
    review = await ProactivityEngine(app, settings).build_weekly_review(
        now=datetime(2026, 12, 20, 19, tzinfo=TZ)
    )
    assert review is not None
    text, history = review
    assert text == history and "💳" not in text
