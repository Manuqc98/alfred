"""Pruebas unitarias para la integración REST local y KPIs de Folio en Alfred."""

import pytest

from alfred.finance.folio_api import _validate_base_url, import_extract, start_bank_auth
from alfred.finance.update import _kpi_lines, format_sync_summary


def test_validate_base_url_allows_loopback_and_rejects_remote():
    assert _validate_base_url("http://127.0.0.1:8791/") == "http://127.0.0.1:8791"
    with pytest.raises(ValueError):
        _validate_base_url("https://example.com")
    with pytest.raises(ValueError):
        _validate_base_url("http://192.168.1.10:8791")


@pytest.mark.asyncio
async def test_import_extract_rejects_path_traversal():
    with pytest.raises(ValueError):
        await import_extract("../secret.pdf", token_path="/tmp/nonexistent")
    with pytest.raises(ValueError):
        await import_extract("sub/file.csv", token_path="/tmp/nonexistent")


@pytest.mark.asyncio
async def test_start_bank_auth_rejects_non_psd2_provider():
    with pytest.raises(ValueError):
        await start_bank_auth("ibkr", token_path="/tmp/nonexistent")


def test_kpi_lines_formats_goals_ratios_and_spending():
    lines = _kpi_lines(
        {
            "liquidityPct": 7.72,
            "debtToAssetsPct": 21.83,
            "ibkrLeveragePct": 65.16,
            "emergencyFundGoalEur": 6000.0,
            "emergencyFundCurrentEur": 2995.11,
            "emergencyFundProgressPct": 49.92,
            "netWorthGoalEur": 40000.0,
            "netWorthProgressPct": 75.79,
            "currentMonthSpendingEur": 850.0,
            "spendingDeltaPct": -12.5,
        },
        "EUR",
    )
    joined = "\n".join(lines)
    assert "Liquidez: 7.7%" in joined
    assert "Apalancamiento IBKR: 65.2%" in joined
    assert "49.9%" in joined
    assert "75.8%" in joined
    assert "-12.5% vs mes ant." in joined


def test_format_sync_summary_renders_statuses():
    html = format_sync_summary(
        {
            "ibkr": {"status": "needs_reauth"},
            "banks": {"status": "ok"},
            "tradeRepublic": {"status": "needs_reauth"},
            "obsidian": {"status": "written", "canvas": {"status": "written"}},
        }
    )
    assert "IBKR" in html and "needs_reauth" in html
    assert "Bancos PSD2" in html and "ok" in html
    assert "Canvas Obsidian" in html and "written" in html


def test_is_valid_auth_url_rejects_userinfo_http_and_spaces():
    from alfred.gateway.callbacks import _is_valid_auth_url

    assert _is_valid_auth_url("https://tilisy.enablebanking.com/auth?state=abc")
    assert not _is_valid_auth_url("http://tilisy.enablebanking.com/auth")
    assert not _is_valid_auth_url("https://user:pass@tilisy.enablebanking.com/auth")
    assert not _is_valid_auth_url("https://tilisy.enablebanking.com/auth bad")


@pytest.mark.asyncio
async def test_handle_finance_sync_reports_http_error(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from alfred.finance import folio_api
    from alfred.gateway import callbacks

    monkeypatch.setattr(folio_api, "sync_all", AsyncMock(return_value={"http_status": 401}))
    query = MagicMock()
    query.edit_message_text = AsyncMock()
    query.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot_data = {}

    await callbacks._handle_finance_sync(query, context)

    sent = query.message.reply_text.await_args.args[0]
    assert "HTTP 401" in sent

