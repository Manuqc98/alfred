"""Lectura del bot stocks200WMA en solo lectura, su herramienta, el informe y el vigilante (ADR-037)."""

import json
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alfred.config import Settings
from alfred.finance import stocks200wma
from alfred.finance.stocks200wma import (
    StocksDbError,
    format_market_block,
    format_portfolio_section,
    format_tool_output,
    read_status,
    validate_db_path,
)
from alfred.proactivity.watchers import (
    STOCKS200WMA_SEEN_KEY,
    STOCKS200WMA_WATCHER,
    evaluate_stocks200wma,
)
from alfred.tools.markets import build_market_tools

SCHEMA = """
CREATE TABLE alertas (simbolo TEXT, mercado TEXT, senal TEXT, moneda TEXT, nombre TEXT,
    precio REAL, sma200 REAL, rsi14 REAL, disparada_en TEXT);
CREATE TABLE instantaneas (simbolo TEXT, mercado TEXT, ticker_yahoo TEXT, moneda TEXT,
    nombre TEXT, en_watchlist INTEGER, en_cartera INTEGER, precio REAL, sma200 REAL,
    distancia_pct REAL, rsi14 REAL, velas INTEGER, actualizada_en TEXT);
CREATE TABLE meta (clave TEXT PRIMARY KEY, valor TEXT);
"""


def _db(tmp_path: Path, version: int = 2) -> Path:
    path = tmp_path / "estado.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA synchronous = OFF")
    db.executescript(SCHEMA)
    db.execute(f"PRAGMA user_version = {version}")
    rows = [
        ("ACME", "NASDAQ", "ACME", "USD", "Acme <b>Corp</b>", 0, 1, 100.0, 95.0, 5.26, 48.0),
        ("BETA", "XETRA", "BETA.DE", "EUR", "Beta AG", 1, 0, 50.0, 52.0, -3.85, 35.0),
        ("bad sym!", "NASDAQ", "X", "USD", "Malo", 1, 0, 1.0, 1.0, 0.0, 50.0),
        ("NANV", "NYSE", "N", "USD", "Nan", 1, 0, float("nan"), None, None, None),
    ]
    db.executemany(
        "INSERT INTO instantaneas VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 300, "
        "'2026-12-24T22:00:00+01:00')",
        rows,
    )
    db.execute(
        "INSERT INTO alertas VALUES ('BETA', 'XETRA', 'BUY', 'EUR', 'Beta AG', 50.0, 52.0, 35.0, "
        "'2026-12-20T22:00:00+01:00')"
    )
    db.execute(
        "INSERT INTO meta VALUES ('vix_ultimo', ?)",
        (json.dumps({"valor": 18.5, "actualizada_en": "2026-12-24T22:00:00+01:00"}),),
    )
    db.execute("INSERT INTO meta VALUES ('yahoo_ok', '1')")
    db.execute("INSERT INTO meta VALUES ('cartera_ok', '0')")
    db.commit()
    db.close()
    return path


def test_read_status_sanitizes_rows_and_reads_meta(tmp_path):
    status = read_status(_db(tmp_path))
    assert [s.simbolo for s in status.snapshots] == ["ACME", "BETA"]
    acme = status.snapshots[0]
    assert acme.en_cartera and "<" not in acme.nombre
    assert status.vix == 18.5 and status.yahoo_ok is True and status.cartera_ok is False
    assert [s.key for s in status.signals] == ["BETA|XETRA|BUY|2026-12-20T22:00:00+01:00"]
    assert status.last_cycle.startswith("2026-12-24")


def test_read_status_rejects_other_schema_versions(tmp_path):
    with pytest.raises(StocksDbError, match="esquema no compatible"):
        read_status(_db(tmp_path, version=1))


def test_validate_db_path_requires_absolute_regular_non_symlink(tmp_path):
    real = _db(tmp_path)
    link = tmp_path / "enlace.sqlite3"
    link.symlink_to(real)
    assert validate_db_path(str(real)) == real
    for bad in ("", "relativa.sqlite3", str(link), str(tmp_path)):
        with pytest.raises(StocksDbError):
            validate_db_path(bad)


def test_tool_output_views_are_short_and_without_recommendations(tmp_path):
    status = read_status(_db(tmp_path))
    summary = format_tool_output(status)
    assert "VIX: 18,50" in summary and "Señal de compra en BETA.XETRA" in summary
    assert len(summary) <= stocks200wma.TOOL_MAX_CHARS
    portfolio = format_tool_output(status, vista="cartera")
    assert "ACME.NASDAQ" in portfolio and "BETA.XETRA (Beta AG): 50" not in portfolio
    assert "ACME" in format_tool_output(status, simbolo="acme")
    assert "No hay datos" in format_tool_output(status, simbolo="ZZZ")
    assert "no válido" in format_tool_output(status, simbolo="a b")


async def test_tool_reports_missing_database_without_raising(tmp_path):
    settings = Settings(
        telegram_bot_token="x:y",
        telegram_allowed_user_id=1,
        stocks200wma_db_path=str(tmp_path / "no.sqlite3"),
    )
    tool = build_market_tools(settings)[0]
    assert tool.spec.name == "stocks200wma_status"
    assert len(tool.spec.description) <= 300
    assert "no disponible" in await tool.handler({})


def test_portfolio_section_and_market_block(tmp_path):
    status = read_status(_db(tmp_path))
    section = format_portfolio_section(status)
    assert section and section.startswith("📐 <b>200 WMA de la cartera</b>")
    assert "ACME" in section and "BETA" not in section and "VIX" in section
    block = format_market_block(status)
    assert "🟢 compra <b>BETA</b>" in block and "⚠️" in block


def test_watcher_seeds_first_then_alerts_new_signals(tmp_path):
    status = read_status(_db(tmp_path))
    first = evaluate_stocks200wma({}, status.signals)
    assert not first.alerts and STOCKS200WMA_SEEN_KEY in first.state_updates
    state = dict(first.state_updates)
    assert evaluate_stocks200wma(state, status.signals).alerts == ()

    new = [
        stocks200wma.Signal(f"S{i}", "NYSE", "SELL", "USD", "", 1.0, None, None, "2026-12-25")
        for i in range(12)
    ]
    outcome = evaluate_stocks200wma(state, list(status.signals) + new)
    (alert,) = outcome.alerts
    assert "… y 2 más." in alert.text
    assert alert.record_text and "S0 (venta)" in alert.record_text
    seen = json.loads(alert.state_updates[STOCKS200WMA_SEEN_KEY])
    assert len(seen) == 13


def test_watcher_trigger_needs_path_and_interval():
    base = {"telegram_bot_token": "x:y", "telegram_allowed_user_id": 1}
    zone = ZoneInfo("Europe/Madrid")
    assert STOCKS200WMA_WATCHER.trigger(Settings(**base), zone) is None
    on = Settings(**base, stocks200wma_db_path="/tmp/x.sqlite3")
    assert STOCKS200WMA_WATCHER.trigger(on, zone) is not None
    off = Settings(
        **base, stocks200wma_db_path="/tmp/x.sqlite3", stocks200wma_watch_interval_minutes=0
    )
    assert STOCKS200WMA_WATCHER.trigger(off, zone) is None


def test_read_status_opens_sqlite_readonly_so_insert_fails(tmp_path, monkeypatch):
    path = _db(tmp_path)
    opened: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        opened.append((str(database), bool(kwargs.get("uri"))))
        conn = real_connect(database, *args, **kwargs)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO meta VALUES ('ro_check', '1')")
        return conn

    monkeypatch.setattr(stocks200wma.sqlite3, "connect", spy_connect)
    status = read_status(path)
    assert status.snapshots
    assert opened == [(f"{path.resolve().as_uri()}?mode=ro", True)]


def test_tool_output_truncates_above_3000_chars_and_sanitizes_newlines():
    snaps = tuple(
        stocks200wma.Snapshot(
            simbolo=f"S{i:03d}",
            mercado="NYSE",
            moneda="USD",
            nombre=stocks200wma.clean_name(f"Empresa {i}\ncon <b>salto</b> y " + "x" * 60),
            en_watchlist=True,
            en_cartera=True,
            precio=100.0 + i,
            sma200=95.0,
            distancia_pct=5.0,
            rsi14=50.0,
            actualizada_en="2026-12-24T22:00:00+01:00",
        )
        for i in range(80)
    )
    status = stocks200wma.StocksStatus(snapshots=snaps)
    out = format_tool_output(status, vista="cartera")
    assert len(out) <= stocks200wma.TOOL_MAX_CHARS
    assert out.endswith("\n…")
    assert all("\n" not in s.nombre and "<" not in s.nombre and len(s.nombre) <= 40 for s in snaps)


def test_watcher_does_not_repeat_alert_after_commit(tmp_path):
    status = read_status(_db(tmp_path))
    state = dict(evaluate_stocks200wma({}, status.signals).state_updates)
    extra = stocks200wma.Signal("NEW1", "NYSE", "BUY", "USD", "", 10.0, 9.0, 30.0, "2026-12-25")
    first = evaluate_stocks200wma(state, list(status.signals) + [extra])
    assert len(first.alerts) == 1
    committed = dict(first.alerts[0].state_updates)
    assert evaluate_stocks200wma(committed, list(status.signals) + [extra]).alerts == ()


async def test_run_ibkr_report_survives_broken_stocks_db_and_appends_when_valid(tmp_path):
    from unittest.mock import AsyncMock, MagicMock

    from alfred.proactivity.engine import ProactivityEngine

    mcp = MagicMock()
    mcp.call_json = AsyncMock(
        side_effect=lambda name, *_a, **_kw: (
            {
                "positions": [
                    {
                        "symbol": "ACME",
                        "quantity": 10,
                        "marketValue": 1000.0,
                        "currency": "EUR",
                        "costBasis": 900.0,
                        "unrealizedPnl": 100.0,
                        "unrealizedPnlPct": 11.1,
                    }
                ],
                "totalMarketValue": 1000.0,
                "currency": "EUR",
                "asOf": "2026-12-24",
            }
            if name == "ledger_positions"
            else {"providers": [], "totalNetWorth": 1000.0, "currency": "EUR"}
        )
    )
    app = MagicMock()
    app.bot_data = {"mcp_manager": mcp}

    broken = Settings(
        telegram_bot_token="x:y",
        telegram_allowed_user_id=1,
        database_path=tmp_path / "t.db",
        stocks200wma_db_path=str(tmp_path / "no-existe.sqlite3"),
    )
    report_broken = await ProactivityEngine(app, broken).run_ibkr_report()
    assert "Cartera de inversión" in report_broken and "200 WMA de la cartera" not in report_broken

    valid = Settings(
        telegram_bot_token="x:y",
        telegram_allowed_user_id=1,
        database_path=tmp_path / "t.db",
        stocks200wma_db_path=str(_db(tmp_path)),
    )
    report_ok = await ProactivityEngine(app, valid).run_ibkr_report()
    assert "200 WMA de la cartera" in report_ok and "ACME" in report_ok
