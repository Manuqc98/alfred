"""Tests del informe de IBKR, la actualización de patrimonio y los extractos por Telegram."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode

from alfred.finance.ibkr_report import (
    FLEX_STATEMENT_FILE,
    format_ibkr_report,
    parse_flex_positions,
)
from alfred.finance.update import sync_ibkr, update_wealth
from alfred.vault.capture import ExtractStore

POSITIONS_HEADER = (
    '"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Description",'
    '"ReportDate","Quantity","PositionValue","CostBasisMoney","FifoPnlUnrealized","LevelOfDetail"'
)
FLEX_CSV = "\n".join(
    [
        '"ClientAccountID","CurrencyPrimary","ReportDate","Cash"',
        '"U1","EUR","20261113","100"',
        POSITIONS_HEADER,
        '"U1","USD","0.9","STK","AAPL","APPLE INC","20261113","10","2000","1000","1000","SUMMARY"',
        '"U1","USD","0.9","STK","AAPL","APPLE INC","20261113","10","2000","1000","1000","LOT"',
        '"U1","EUR","1","STK","SAN","BANCO <SANTANDER>","20261113","100","400","500","-100","SUMMARY"',
        '"U1","EUR","1","STK","IBE","IBERDROLA","20261113","50","550","500","50","SUMMARY"',
        '"U1","EUR","1","STK","OLD","VENDIDA","20261113","0","0","0","0","SUMMARY"',
    ]
)


@pytest.fixture
def flex_file(tmp_path) -> Path:
    path = tmp_path / FLEX_STATEMENT_FILE
    path.write_text(FLEX_CSV, encoding="utf-8")
    return path


def test_parse_flex_positions_converts_to_base_and_skips_lots(flex_file):
    report = parse_flex_positions(flex_file)

    assert report.base_currency == "EUR"
    assert report.report_date == datetime(2026, 11, 13).date()
    assert [p.symbol for p in report.positions] == ["AAPL", "SAN", "IBE"]
    aapl = report.positions[0]
    assert (aapl.value_base, aapl.cost_base, aapl.pnl_base) == pytest.approx((1800, 900, 900))
    assert aapl.return_pct == pytest.approx(100.0)  # En USD, sin efecto divisa
    assert report.total_value == pytest.approx(2750)
    assert report.total_pnl == pytest.approx(850)


def test_parse_flex_requires_the_positions_section(tmp_path):
    path = tmp_path / FLEX_STATEMENT_FILE
    path.write_text('"ClientAccountID","Cash"\n"U1","100"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="posiciones abiertas"):
        parse_flex_positions(path)


def test_format_ibkr_report(flex_file):
    text = format_ibkr_report(parse_flex_positions(flex_file))

    assert "Posiciones al cierre del 13/11/2026" in text
    assert "Valor: <b>2.750,00 €</b>" in text and "+850,00 €" in text
    winners = text.split("🟢")[1].split("🔴")[0]
    assert winners.index("AAPL") < winners.index("IBE")  # Ordenadas por rentabilidad
    losers = text.split("🔴")[1].split("📊")[0]
    assert "SAN</b> · −20,0 % (−100,00 €)" in losers and "AAPL" not in losers
    assert "BANCO &lt;SANTANDER&gt;" in text  # Descripción escapada
    assert "OLD" not in text


def test_format_ibkr_report_flags_a_failed_sync(flex_file):
    text = format_ibkr_report(parse_flex_positions(flex_file), sync_error="Token expirado")
    assert "No se pudo sincronizar con IBKR (Token expirado)" in text
    assert "del 13/11/2026" in text


def _mcp(responses):
    from alfred.mcp.client import parse_mcp_json

    mcp = MagicMock()
    mcp.call_tool = AsyncMock(side_effect=lambda name, args: responses[name])

    async def _call_json(name, args=None):
        return parse_mcp_json(name, await mcp.call_tool(name, dict(args or {})))

    mcp.call_json = AsyncMock(side_effect=_call_json)
    return mcp


async def test_sync_ibkr_reports_errors():
    assert await sync_ibkr(_mcp({"broker_sync": json.dumps({"status": "SUCCESS"})})) is None
    error = await sync_ibkr(_mcp({"broker_sync": json.dumps({"status": "ERROR", "error": "1012"})}))
    assert error == "1012"
    assert "no configurado" in (await sync_ibkr(_mcp({"broker_sync": "Error: no configurado"})))


async def test_update_wealth_summarises_each_source_and_net_worth():
    mcp = _mcp(
        {
            "finance_sync": json.dumps(
                {
                    "status": "success",
                    "import_results": [{"status": "SUCCESS"}, {"status": "SKIPPED"}],
                }
            ),
            "broker_sync": json.dumps({"status": "SUCCESS"}),
            "openbanking_sync": "Error: consentimiento caducado",
            "finance_get_summary": json.dumps(
                {
                    "net_worth": 25000.5,
                    "total_gross_assets": 30000,
                    "total_liabilities": 4999.5,
                    "platforms": [
                        {"display_name": "Banco A", "total_assets": 5000},
                        {"display_name": "Broker B", "total_assets": 25000},
                        {"display_name": "Vacía", "total_assets": 0},
                    ],
                }
            ),
        }
    )

    text = await update_wealth(mcp)

    assert "✅ Extractos del vault (1 importados, 1 ya estaban o se omitieron)" in text
    assert "✅ Interactive Brokers" in text
    assert "⚠️ Bancos (Open Banking): Error: consentimiento caducado" in text
    assert "Patrimonio neto: <b>25.000,50 €</b>" in text
    assert text.index("Broker B") < text.index("Banco A") and "Vacía" not in text


def test_extract_store_never_overwrites_and_stays_in_its_folder(tmp_path):
    store = ExtractStore(tmp_path, "99_Attachments/Finanzas/Extractos")
    now = datetime(2027, 1, 3, 17, 5, tzinfo=ZoneInfo("Europe/Madrid"))

    first = store.save("Extracto.pdf", b"a", now=now)
    second = store.save("Extracto.pdf", b"b", now=now)
    sneaky = store.save("../../../etc/passwd.csv", b"c", now=now)

    folder = tmp_path / "99_Attachments/Finanzas/Extractos"
    assert first == folder / "Extracto.pdf" and first.read_bytes() == b"a"
    assert second == folder / "Extracto_20270103-170500.pdf" and second.read_bytes() == b"b"
    assert sneaky.parent == folder and sneaky.name == "passwd.csv"
    with pytest.raises(ValueError, match="Solo guardo extractos"):
        store.save("virus.exe", b"x")
    with pytest.raises(ValueError, match="fuera del vault"):
        ExtractStore(tmp_path, "../fuera").save("a.pdf", b"x")


async def test_ibkr_weekly_job_syncs_reports_and_records(tmp_path, flex_file):
    from alfred.config import Settings
    from alfred.memory.db import init_db
    from alfred.memory.schedules import list_jobs
    from alfred.proactivity.engine import ProactivityEngine

    db = tmp_path / "jobs.db"
    await init_db(db)
    extracts = tmp_path / "vault" / "Extractos"
    extracts.mkdir(parents=True)
    flex_file.rename(extracts / FLEX_STATEMENT_FILE)
    settings = Settings(
        telegram_bot_token="t",
        telegram_allowed_user_id=7,
        database_path=db,
        vault_path=tmp_path / "vault",
        finance_extracts_dir="Extractos",
    )
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.record_proactive_message = AsyncMock()
    mcp = _mcp({"broker_sync": json.dumps({"status": "SUCCESS"})})
    app.bot_data = {"allowed_user_id": 7, "orchestrator": orchestrator, "mcp_manager": mcp}
    engine = ProactivityEngine(app, settings)
    await engine._seed_system_jobs()
    job = next(j for j in await list_jobs(db) if j.system_key == "ibkr_weekly")

    assert job.spec == "0 15 * * fri"
    await engine._run_job(job.id)

    mcp.call_tool.assert_awaited_once_with("broker_sync", {})
    sent = app.bot.send_message.await_args.kwargs
    assert sent["parse_mode"] == ParseMode.HTML and "Las que más ganan" in sent["text"]
    recorded = orchestrator.record_proactive_message.await_args.args
    assert recorded[1] == "Informe semanal de IBKR" and "<b>" not in recorded[2]


async def test_document_with_extract_tag_is_saved_without_llm(tmp_path):
    from alfred.gateway.handlers import FIN_UPDATE_CALLBACK, document_message_handler

    update = MagicMock()
    update.message.caption = "Estado de cuenta #Extracto"
    update.message.document.file_name = "Extracto_Q4.pdf"
    update.message.document.file_size = 3
    tg_file = MagicMock()
    tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"pdf"))
    update.message.document.get_file = AsyncMock(return_value=tg_file)
    update.message.reply_text = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.process_user_message = AsyncMock()
    context = MagicMock()
    context.bot_data = {
        "extract_store": ExtractStore(tmp_path, "Extractos"),
        "orchestrator": orchestrator,
    }

    await document_message_handler(update, context)

    assert (tmp_path / "Extractos" / "Extracto_Q4.pdf").read_bytes() == b"pdf"
    orchestrator.process_user_message.assert_not_called()
    reply = update.message.reply_text.await_args
    assert "Extracto_Q4.pdf" in reply.args[0]
    button = reply.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == FIN_UPDATE_CALLBACK


async def test_finance_update_button_runs_the_update(monkeypatch):
    from alfred.gateway import callbacks, handlers

    monkeypatch.setattr(callbacks, "update_wealth", AsyncMock(return_value="💶 listo"))
    update = MagicMock()
    query = update.callback_query
    query.data = handlers.FIN_UPDATE_CALLBACK
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {"mcp_manager": MagicMock()}

    await handlers.callback_query_handler(update, context)

    query.message.reply_text.assert_awaited_once_with("💶 listo", parse_mode=ParseMode.HTML)
