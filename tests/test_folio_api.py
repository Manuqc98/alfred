"""Pruebas unitarias para la integración REST local y KPIs de Folio en Alfred."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from alfred.finance.folio_api import (
    _validate_base_url,
    format_import_result,
    import_extract,
    start_bank_auth,
)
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


# ---------------------------------------------------------------- veredicto de Folio (#extracto)


def _imported(**extra):
    base = {
        "status": "imported",
        "http_status": 201,
        "source": "ing_savings",
        "linesImported": 12,
        "linesSkipped": 3,
        "linesIgnored": 0,
        "warnings": [],
    }
    return {**base, **extra}


def test_import_result_reports_what_folio_inserted():
    text = format_import_result(_imported())
    assert text.startswith("✅ Folio lo ha importado (<code>ing_savings</code>): <b>12</b> líneas")
    assert "3 ya existentes" in text and "ignoradas" not in text and "⚠️" not in text


def test_import_result_shows_folio_warnings_escaped_and_capped():
    warnings = [{"lineNo": n, "message": f"Fecha <rara> en fila {n}"} for n in range(1, 6)]
    warnings += ["basura", None, {"message": "Sin línea\ncon salto"}]
    text = format_import_result(_imported(warnings=warnings))
    assert "⚠️ Folio avisa de 6 línea(s)" in text
    assert "• línea 1: Fecha &lt;rara&gt; en fila 1" in text
    assert text.count("• línea") == 3 and "• … y 3 más." in text
    assert "<rara>" not in text


def test_already_imported_changes_nothing():
    text = format_import_result({"status": "already_imported", "http_status": 200})
    assert "ya estaba importado" in text and "✅" not in text


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            {"status": "ambiguous", "http_status": 422, "candidates": ["ing", "<n26>"]},
            "encaja con varios formatos (ing, &lt;n26&gt;)",
        ),
        ({"status": "unrecognized", "http_status": 422}, "no reconoce el formato"),
        (
            {"status": "unrecognized_format", "http_status": 422, "error": "PDF sin <tabla>"},
            "(PDF sin &lt;tabla&gt;)",
        ),
        (
            {"error": "File not found in the extracts directory.", "http_status": 404},
            "File not found",
        ),
        ({"http_status": 401}, "rechazó el token"),
        ({"http_status": 500}, "HTTP 500"),
        ({}, "sin respuesta"),
        ({"status": ["x"], "http_status": "201"}, "sin respuesta"),
    ],
)
def test_rejections_are_never_reported_as_imported(result, expected):
    text = format_import_result(result)
    assert expected in text and text.startswith("⚠️") and "✅" not in text


@pytest.mark.parametrize(
    "result",
    [
        {"status": "imported", "http_status": 500},
        {"status": "imported", "http_status": 422, "linesImported": 99},
        {"status": "imported"},
        {"status": "already_imported", "http_status": 404},
    ],
)
def test_a_success_status_with_an_error_code_is_not_trusted(result):
    assert "✅" not in format_import_result(result)
    assert "ya estaba importado" not in format_import_result(result)


@pytest.mark.parametrize("value", [-5, True, "12", None, 3.7, [1]])
def test_counts_with_wrong_types_become_zero(value):
    text = format_import_result(_imported(linesImported=value, linesSkipped=value))
    assert "<b>0</b> líneas nuevas" in text and "ya existentes" not in text


def test_long_or_multiline_details_are_flattened():
    text = format_import_result(
        {"status": "unrecognized_format", "http_status": 422, "error": "a\nb\u202e" + "x" * 900}
    )
    assert "\n" not in text and "\u202e" not in text and len(text) < 400


def _extract_update(name="Extracto ING.pdf"):
    update = MagicMock()
    update.callback_query = None
    update.message.caption = "#extracto"
    update.message.reply_text = AsyncMock()
    update.message.document.file_name = name
    update.message.document.file_size = 3
    telegram_file = MagicMock()
    telegram_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"pdf"))
    update.message.document.get_file = AsyncMock(return_value=telegram_file)
    return update


def _extract_context(tmp_path):
    from alfred.vault.capture import ExtractStore

    vault = tmp_path / "vault"
    (vault / "Extractos").mkdir(parents=True)
    context = MagicMock()
    context.bot_data = {
        "extract_store": ExtractStore(vault, "Extractos", timezone="Europe/Madrid"),
        "folio_token_path": str(tmp_path / "token"),
        "orchestrator": None,
    }
    return context, vault


async def test_extract_is_saved_and_handed_to_folio_by_name_only(tmp_path, monkeypatch):
    from alfred.finance import folio_api
    from alfred.gateway.handlers import document_message_handler

    calls = []

    async def fake_import(file_name, *, token_path, base_url=folio_api.DEFAULT_FOLIO_BASE_URL):
        calls.append((file_name, token_path, base_url))
        return _imported()

    monkeypatch.setattr(folio_api, "import_extract", fake_import)
    context, vault = _extract_context(tmp_path)
    update = _extract_update()

    await document_message_handler(update, context)

    saved = list((vault / "Extractos").iterdir())
    assert len(saved) == 1 and saved[0].read_bytes() == b"pdf"
    # Alfred solo pasa el nombre: Folio lee, convierte, valida e inserta
    assert calls == [(saved[0].name, str(tmp_path / "token"), "http://127.0.0.1:8791")]
    reply = update.message.reply_text.await_args.args[0]
    assert "📥 Guardado en" in reply and "✅ Folio lo ha importado" in reply


async def test_folio_rejection_keeps_the_file_and_says_so(tmp_path, monkeypatch):
    from alfred.finance import folio_api
    from alfred.gateway.handlers import document_message_handler

    monkeypatch.setattr(
        folio_api,
        "import_extract",
        AsyncMock(return_value={"status": "unrecognized", "http_status": 422, "candidates": []}),
    )
    context, vault = _extract_context(tmp_path)
    update = _extract_update()

    await document_message_handler(update, context)

    assert len(list((vault / "Extractos").iterdir())) == 1
    reply = update.message.reply_text.await_args.args[0]
    assert "Folio no lo ha importado" in reply and "✅" not in reply


async def test_folio_down_does_not_lose_the_file_or_leak_the_error(tmp_path, monkeypatch, caplog):
    from alfred.finance import folio_api
    from alfred.gateway.handlers import document_message_handler

    monkeypatch.setattr(
        folio_api, "import_extract", AsyncMock(side_effect=RuntimeError("token abc123 secreto"))
    )
    context, vault = _extract_context(tmp_path)
    update = _extract_update()

    with caplog.at_level("DEBUG", logger="alfred"):
        await document_message_handler(update, context)

    assert len(list((vault / "Extractos").iterdir())) == 1
    reply = update.message.reply_text.await_args.args[0]
    assert "no pude contactar con Folio" in reply and "abc123" not in reply
    assert "abc123" not in caplog.text


@pytest.mark.parametrize("name", ["../../etc/passwd.pdf", "malware.exe", "nota.md"])
async def test_extract_never_escapes_the_folder_nor_accepts_other_types(
    tmp_path, monkeypatch, name
):
    from alfred.finance import folio_api
    from alfred.gateway.handlers import document_message_handler

    importer = AsyncMock(return_value=_imported())
    monkeypatch.setattr(folio_api, "import_extract", importer)
    context, vault = _extract_context(tmp_path)

    await document_message_handler(_extract_update(name), context)

    inside = list((vault / "Extractos").iterdir())
    assert all(path.parent == vault / "Extractos" for path in inside)
    assert not (tmp_path / "etc").exists()
    if not name.endswith(".pdf"):
        assert inside == []
        importer.assert_not_called()
