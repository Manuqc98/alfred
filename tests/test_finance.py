"""Tests del informe de cartera y del resumen de patrimonio (solo Folio) y de los extractos."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode

from alfred.finance.ibkr_report import _week_before, as_float, format_ibkr_report
from alfred.finance.update import FOLIO_UNAVAILABLE, update_wealth
from alfred.vault.capture import ExtractStore

# Únicas herramientas financieras que Alfred invoca (ADR-029/030): lecturas agregadas de Folio
FOLIO_LEDGER_TOOLS = {
    "ledger_import_status",
    "ledger_balances",
    "ledger_positions",
    "ledger_net_worth",
    "ledger_consents",
    "ledger_spending",
    "ledger_kpis",
}

POSITIONS = {
    "asOf": "2026-12-04",
    "baseCurrency": "EUR",
    "totalMarketValueBase": 2750,
    "positions": [
        {"symbol": "SAN", "name": "BANCO <SANTANDER>", "quantity": 100, "marketValueBase": 400},
        {"symbol": "AAPL", "name": "APPLE INC", "quantity": 10, "marketValueBase": 1800},
        {"symbol": "IBE", "name": "IBERDROLA", "quantity": 50, "marketValueBase": 550},
        {"symbol": "OLD", "name": "VENDIDA", "quantity": 0, "marketValueBase": 0},
        {"symbol": "XYZ", "name": "SIN PRECIO", "quantity": 3},
    ],
    "truncated": False,
}


def _day(day, net, by_provider, assets=None, debt=0.0):
    return {
        "date": day,
        "assetsEur": assets if assets is not None else net + debt,
        "liabilitiesEur": debt,
        "netWorthEur": net,
        "byProvider": by_provider,
    }


def _provider(provider, net, *, cash=0.0, positions=0.0, debt=0.0):
    return {
        "provider": provider,
        "cashEur": cash,
        "positionsEur": positions,
        "assetsEur": max(cash, 0) + positions,
        "liabilitiesEur": debt,
        "netWorthEur": net,
    }


NET_WORTH = {
    "baseCurrency": "EUR",
    "days": [
        # Más reciente primero, como lo devuelve Folio
        _day(
            "2026-12-04",
            25000.5,
            [
                _provider("ibkr", 2500, cash=-250, positions=2750),
                _provider("ing", 18000.5, cash=20000.5, debt=2000),
                _provider("kutxabank", 4500, cash=4500),
                _provider("trade_republic", 0),
            ],
            assets=27250.5,
            debt=2250,
        ),
        _day("2026-11-27", 24000, [_provider("ibkr", 2300, cash=-200, positions=2500)]),
    ],
    "truncated": False,
}

CONSENTS = {
    "consents": [
        {
            "provider": "ing",
            "status": "active",
            "validUntil": "2027-03-01T00:00:00Z",
            "daysRemaining": 84,
            "lastSyncedAt": "2026-12-06T08:00:00Z",
        },
        {"provider": "kutxabank", "status": "needs_reauth"},
    ]
}


def _mcp(responses):
    """MCPManager falso: responde solo a las herramientas dadas y anota cada llamada."""
    from alfred.mcp.client import parse_mcp_json

    mcp = MagicMock()
    mcp.has_tool = MagicMock(return_value=True)
    mcp.connect_server = AsyncMock(return_value=True)

    async def _call_tool(name, args):
        if name not in responses:
            raise ValueError(f"Herramienta '{name}' no disponible")
        value = responses[name]
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value)

    mcp.call_tool = AsyncMock(side_effect=_call_tool)

    async def _call_json(name, args=None):
        return parse_mcp_json(name, await mcp.call_tool(name, dict(args or {})))

    mcp.call_json = AsyncMock(side_effect=_call_json)
    return mcp


def _called(mcp):
    return {call.args[0] for call in mcp.call_tool.await_args_list}


def test_format_ibkr_report_from_folio_positions_and_providers():
    text = format_ibkr_report(POSITIONS, NET_WORTH)

    assert "Datos de Folio (solo lectura) al 04/12/2026" in text
    assert "Valor de mercado: <b>2.750,00 €</b> · 4 posiciones" in text
    listing = text.split("📊")[1].split("🏦")[0]
    assert listing.index("AAPL") < listing.index("IBE") < listing.index("SAN")  # Por valor
    assert "AAPL</b> (APPLE INC) · 1.800,00 € · 65,5 % del total" in listing
    assert "BANCO &lt;SANTANDER&gt;" in listing  # Nombre escapado
    assert "XYZ</b> (SIN PRECIO) · sin precio conocido" in listing
    assert "OLD" not in text
    providers = text.split("🏦")[1]
    assert "IBKR: posiciones 2.750,00 € · margen −250,00 € · neto <b>2.500,00 €</b>" in providers
    assert "(+200,00 € en la semana)" in providers
    assert "Trade Republic: posiciones 0,00 €" in providers


def test_format_ibkr_report_without_positions_or_net_worth():
    text = format_ibkr_report({"asOf": None, "positions": []})
    assert "No hay posiciones abiertas." in text and "🏦" not in text


def _real_positions(**extra):
    """`ledger_positions` sin argumentos tal como lo serializa Folio: `asOf` nulo."""
    rows = [
        {"symbol": "AAPL", "quantity": 10, "marketValueBase": 1800, "priceDate": "2026-12-03"},
        {"symbol": "IBE", "quantity": 50, "marketValueBase": 550, "priceDate": "2026-12-05"},
        {"symbol": "OLD", "quantity": 0, "marketValueBase": 0, "priceDate": "2026-12-06"},
        {"symbol": "XYZ", "quantity": 3, "priceDate": "no-es-fecha"},
    ]
    return {"asOf": None, "baseCurrency": "EUR", "positions": rows, **extra}


def test_format_ibkr_report_without_as_of_uses_latest_open_price_date():
    text = format_ibkr_report(_real_positions(), NET_WORTH)
    # 05/12 es el priceDate más reciente de una posición abierta (OLD está cerrada)
    assert "Datos de Folio (solo lectura) al 05/12/2026," in text
    assert "fecha desconocida" not in text


def test_format_ibkr_report_without_as_of_or_price_date_uses_net_worth_day():
    positions = _real_positions()
    for row in positions["positions"]:
        row.pop("priceDate")
    text = format_ibkr_report(positions, NET_WORTH)
    assert "Datos de Folio (solo lectura) al 04/12/2026," in text


def test_format_ibkr_report_without_any_date_omits_it_cleanly():
    positions = _real_positions()
    for row in positions["positions"]:
        row.pop("priceDate")
    text = format_ibkr_report(positions, {"days": [{"date": "mal"}]})
    assert "Datos de Folio (solo lectura), valorados al último precio conocido." in text
    assert "fecha desconocida" not in text and " al ," not in text


@pytest.mark.parametrize("currency", ["<a href='x'>USD</a>", "USD<1"])
def test_format_ibkr_report_escapes_base_currency(currency):
    text = format_ibkr_report({**POSITIONS, "baseCurrency": currency}, NET_WORTH)
    assert "<a href" not in text and "USD<1" not in text
    assert "&lt;" in text


@pytest.mark.parametrize("currency", ["<a href='x'>USD</a>", "USD<1"])
async def test_update_wealth_escapes_base_currency(currency):
    mcp = _mcp({"ledger_net_worth": {**NET_WORTH, "baseCurrency": currency}})
    text = await update_wealth(mcp)
    assert "<a href" not in text and "USD<1" not in text
    assert "&lt;" in text


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
def test_as_float_rejects_non_finite_numbers(value):
    assert as_float(value) == 0.0


@pytest.mark.parametrize("days", ["nan", "inf", "-Infinity"])
async def test_update_wealth_tolerates_non_finite_days_remaining(days):
    consents = {"consents": [{"provider": "ing", "status": "active", "daysRemaining": days}]}
    mcp = _mcp({"ledger_net_worth": NET_WORTH, "ledger_consents": consents})
    text = await update_wealth(mcp)
    assert "✅ ING: activo, caduca en 0 días" in text


def test_week_before_with_extreme_date_has_no_previous_week():
    days = [{"date": "0001-01-01"}]
    assert _week_before(days) is None
    text = format_ibkr_report(POSITIONS, {"days": [_day("0001-01-01", 10, [])]})
    assert "Por proveedor" in text and "en la semana" not in text


async def test_update_wealth_reads_only_folio_and_summarises_net_worth():
    mcp = _mcp(
        {
            "ledger_net_worth": NET_WORTH,
            "ledger_consents": CONSENTS,
            "ledger_import_status": {
                "imports": [{"source": "ing_pdf", "importedAt": "2026-12-05T19:00:00+00:00"}]
            },
        }
    )

    text = await update_wealth(mcp)

    assert "Folio, al 04/12/2026" in text
    assert "Patrimonio neto: <b>25.000,50 €</b>" in text
    assert "Activos 27.250,50 € · Deudas 2.250,00 €" in text
    assert text.index("ING") < text.index("Kutxabank") < text.index("IBKR")  # Por activos
    assert "ING: 18.000,50 € (activos 20.000,50 €, deuda 2.000,00 €)" in text
    assert "Trade Republic" not in text  # Sin activos ni deudas
    assert "✅ ING: activo, caduca en 84 días · última sincronización 06/12/2026" in text
    assert "⚠️ Kutxabank: necesita reautorización" in text
    assert "Última importación: ing_pdf el 05/12/2026" in text
    assert _called(mcp) == {
        "ledger_net_worth",
        "ledger_kpis",
        "ledger_consents",
        "ledger_import_status",
    }
    assert _called(mcp) <= FOLIO_LEDGER_TOOLS


@pytest.mark.parametrize(
    "net_worth",
    [ConnectionError("Folio caído: detalle-privado"), {"days": []}, "no-es-json"],
)
async def test_update_wealth_reports_folio_unavailable_without_details(net_worth):
    mcp = _mcp({"ledger_net_worth": net_worth})
    text = await update_wealth(mcp)
    assert text == FOLIO_UNAVAILABLE and "detalle-privado" not in text
    assert _called(mcp) <= FOLIO_LEDGER_TOOLS


async def test_update_wealth_reconnects_folio_and_tolerates_missing_status():
    mcp = _mcp({"ledger_net_worth": NET_WORTH})
    mcp.has_tool = MagicMock(return_value=False)

    text = await update_wealth(mcp)

    mcp.connect_server.assert_any_await("folio")
    assert "Patrimonio neto: <b>25.000,50 €</b>" in text
    assert "Consentimientos" not in text and "Última importación" not in text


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


async def test_ibkr_weekly_job_reads_folio_reports_and_records(tmp_path):
    from alfred.config import Settings
    from alfred.memory.db import init_db
    from alfred.memory.schedules import list_jobs
    from alfred.proactivity.engine import ProactivityEngine

    db = tmp_path / "jobs.db"
    await init_db(db)
    settings = Settings(telegram_bot_token="t", telegram_allowed_user_id=7, database_path=db)
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.record_proactive_message = AsyncMock()
    mcp = _mcp({"ledger_positions": POSITIONS, "ledger_net_worth": NET_WORTH})
    app.bot_data = {"allowed_user_id": 7, "orchestrator": orchestrator, "mcp_manager": mcp}
    engine = ProactivityEngine(app, settings)
    await engine._seed_system_jobs()
    job = next(j for j in await list_jobs(db) if j.system_key == "ibkr_weekly")

    assert job.spec == "0 15 * * fri"
    await engine._run_job(job.id)

    assert _called(mcp) == {"ledger_positions", "ledger_net_worth"}
    assert _called(mcp) <= FOLIO_LEDGER_TOOLS
    sent = app.bot.send_message.await_args.kwargs
    assert sent["parse_mode"] == ParseMode.HTML and "Datos de Folio" in sent["text"]
    recorded = orchestrator.record_proactive_message.await_args.args
    assert recorded[1] == "Informe semanal de IBKR" and "<b>" not in recorded[2]


@pytest.mark.parametrize("bot_data_mcp", [True, False])
async def test_run_ibkr_report_when_folio_is_down(tmp_path, bot_data_mcp):
    from alfred.config import Settings
    from alfred.proactivity.engine import ProactivityEngine

    app = MagicMock()
    mcp = _mcp({"ledger_positions": ConnectionError("detalle-privado")})
    app.bot_data = {"mcp_manager": mcp} if bot_data_mcp else {}
    settings = Settings(
        telegram_bot_token="t", telegram_allowed_user_id=7, database_path=tmp_path / "x.db"
    )

    text = await ProactivityEngine(app, settings).run_ibkr_report()

    assert "No he podido consultar Folio" in text and "detalle-privado" not in text
    if bot_data_mcp:
        assert _called(mcp) <= FOLIO_LEDGER_TOOLS


async def test_run_ibkr_report_without_net_worth_still_lists_positions(tmp_path):
    from alfred.config import Settings
    from alfred.proactivity.engine import ProactivityEngine

    app = MagicMock()
    app.bot_data = {"mcp_manager": _mcp({"ledger_positions": POSITIONS})}
    settings = Settings(
        telegram_bot_token="t", telegram_allowed_user_id=7, database_path=tmp_path / "x.db"
    )

    text = await ProactivityEngine(app, settings).run_ibkr_report()

    assert "Valor de mercado: <b>2.750,00 €</b>" in text and "🏦" not in text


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

    call = query.message.reply_text.await_args
    assert call.args == ("💶 listo",)
    assert call.kwargs["parse_mode"] == ParseMode.HTML
    assert call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "fin_sync"
