"""Tests del cierre de jornada de la SM1 (ADR-038): contrato v1, formato, huella y vigilante."""

import json
import logging
import os
import sys
import textwrap
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alfred.config import Settings
from alfred.proactivity import sm1_close
from alfred.proactivity.sm1_close import (
    SM1_CLOSE_STATE_KEY,
    close_fingerprint,
    format_close,
    has_bets,
    parse_close_output,
    remember_fingerprint,
    run_close,
    validate_close,
)
from alfred.proactivity.watch import WatchContext
from alfred.proactivity.watchers import SM1_CLOSE_WATCHER, WATCHERS, _check_sm1_close

TZ = ZoneInfo("Europe/Madrid")
NOW = datetime(2027, 1, 11, 9, 0, tzinfo=TZ)


def _block(**overrides):
    block = {
        "apuestas": 2,
        "aciertos": 1,
        "pendientes": 1,
        "apostado_eur": 20.0,
        "beneficio_eur": 4.5,
        "roi_pct": 22.5,
        "clv_medio_pct": 3.1,
    }
    block.update(overrides)
    return block


def _detail(**overrides):
    item = {
        "origen": "pase",
        "partido": "Equipo A – Equipo B",
        "seleccion": "Equipo A",
        "casa": "winamax.es",
        "cuota": 1.85,
        "cuota_cierre": 1.7,
        "clv_pct": 8.8,
        "acierto": True,
        "beneficio_eur": 8.5,
    }
    item.update(overrides)
    return item


def _output(**overrides):
    data = {
        "version": 1,
        "temporada": "2026-2027",
        "jornada": 9,
        "generado": "2027-01-11T08:00:00+00:00",
        "completa": True,
        "jornada_resumen": {"pase": _block(), "reales": None},
        "temporada_resumen": {"pase": _block(apuestas=10, aciertos=6), "reales": None},
        "detalle": [
            _detail(),
            _detail(
                origen="real",
                partido="Equipo C – <D>",
                seleccion="Equipo C",
                acierto=None,
                beneficio_eur=None,
                cuota_cierre=None,
                clv_pct=None,
            ),
        ],
        "avisos": ["Quedan 1 partidos de la jornada sin resultado."],
    }
    data.update(overrides)
    return data


@pytest.fixture
def settings(tmp_path):
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123456789,
        database_path=tmp_path / "t.db",
        sm1_bot_dir=str(tmp_path / "bot"),
        sm1_close_enabled=True,
    )


def test_enabled_needs_the_flag_and_the_bot(tmp_path):
    base = {"telegram_bot_token": "fake:token", "telegram_allowed_user_id": 1}
    assert not sm1_close.is_enabled(Settings(**base, sm1_bot_dir=str(tmp_path)))
    assert not sm1_close.is_enabled(Settings(**base, sm1_close_enabled=True))
    assert sm1_close.is_enabled(Settings(**base, sm1_close_enabled=True, sm1_bot_dir="/x"))
    assert Settings(**base).sm1_close_enabled is False
    assert Settings(**base).sm1_close_hour == 9


def test_valid_output_is_parsed():
    report = validate_close(_output())
    assert report is not None
    assert report.jornada == 9 and report.completa is True
    assert report.jornada_resumen.pase is not None and report.jornada_resumen.reales is None
    assert report.detalle[1].acierto is None and report.detalle[1].cuota_cierre is None
    assert has_bets(report)


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"jornada": "9"},
        {"jornada": True},
        {"completa": "sí"},
        {"temporada": ""},
        {"generado": None},
        {"jornada_resumen": None},
        {"jornada_resumen": {"pase": _block(roi_pct=float("nan")), "reales": None}},
        {"jornada_resumen": {"pase": _block(aciertos=5), "reales": None}},
        {"jornada_resumen": {"pase": _block(apostado_eur=-1), "reales": None}},
        {"jornada_resumen": {"pase": _block(beneficio_eur=10**9), "reales": None}},
        {"temporada_resumen": {"pase": _block(clv_medio_pct="3"), "reales": None}},
        {"detalle": [_detail(origen="otro")]},
        {"detalle": [_detail(cuota=-2)]},
        {"detalle": [_detail(cuota_cierre=0.5)]},
        {"detalle": [_detail(acierto="sí")]},
        {"detalle": [_detail(partido="")]},
        {"detalle": [_detail()] * 41},
        {"avisos": "texto"},
    ],
)
def test_any_out_of_range_value_rejects_the_whole_output(overrides):
    assert validate_close(_output(**overrides)) is None


def test_output_is_read_from_the_last_json_line():
    stdout = b"arrancando\n" + json.dumps(_output()).encode()
    assert parse_close_output(stdout) is not None
    assert parse_close_output(b"no es json") is None
    assert parse_close_output(b"x" * (sm1_close.MAX_STDOUT_BYTES + 1)) is None


def test_no_bets_means_silence():
    empty = validate_close(
        _output(
            jornada_resumen={"pase": None, "reales": None},
            detalle=[],
        )
    )
    assert empty is not None and not has_bets(empty)


def test_format_escapes_and_shows_results():
    text = format_close(validate_close(_output()))
    assert "Cierre de la jornada 9" in text and "2026-2027" in text
    assert "&lt;D&gt;" in text and "<D>" not in text
    assert "✅ Equipo A — Equipo A – Equipo B · 1,85 en Winamax" in text
    assert "cierre 1,70, CLV +8,8 %" in text and "+8,50 €" in text
    assert "⏳ Equipo C" in text
    assert "ROI +22,5 %" in text and "En la temporada" in text
    assert "⚠️ Quedan 1 partidos" in text
    incomplete = format_close(validate_close(_output(completa=False)))
    assert "aún no ha terminado" in incomplete


def test_fingerprint_changes_when_a_pending_bet_settles():
    first = validate_close(_output())
    later = validate_close(
        _output(
            detalle=[
                _detail(),
                _detail(origen="real", partido="Equipo C – <D>", acierto=False, beneficio_eur=-10),
            ]
        )
    )
    assert close_fingerprint(first) == close_fingerprint(validate_close(_output()))
    assert close_fingerprint(first) != close_fingerprint(later)
    raw = None
    for index in range(20):
        raw = remember_fingerprint(raw, f"h{index}")
    stored = json.loads(raw)
    assert len(stored) == sm1_close.MAX_FINGERPRINTS and stored[-1] == "h19"


# ----------------------------------------------------------------------
# Ejecución del bot (bot falso con el Python del entorno de pruebas)
# ----------------------------------------------------------------------


def _fake_bot(settings: Settings, body: str) -> Path:
    bot = Path(settings.sm1_bot_dir)
    (bot / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, bot / ".venv" / "bin" / "python")
    (bot / "main.py").write_text(textwrap.dedent(body), encoding="utf-8")
    return bot


async def test_run_close_uses_the_close_flag_and_a_minimal_env(settings, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secreto-de-alfred")
    output = json.dumps(_output())
    _fake_bot(
        settings,
        f"""
        import os, sys
        assert sys.argv[1:] == ["--cierre-jornada"]
        assert "TELEGRAM_BOT_TOKEN" not in os.environ
        print({output!r})
        """,
    )
    result = await run_close(settings)
    assert result.error == "" and result.report is not None


async def test_run_close_reports_the_bot_error_without_logging_it(settings, caplog):
    bot = _fake_bot(
        settings,
        """
        import json, sys
        print(json.dumps({"version": 1, "error": "la RFEVB no responde <x>"}))
        sys.exit(1)
        """,
    )
    with caplog.at_level(logging.INFO):
        result = await run_close(settings)
    assert result.report is None and result.error == "la RFEVB no responde <x>"
    assert "RFEVB" not in caplog.text

    (bot / "main.py").write_text("import sys\nprint('datos privados')\nsys.exit(3)\n")
    with caplog.at_level(logging.INFO):
        result = await run_close(settings)
    assert result.error == "el bot terminó con el código 3" and "datos privados" not in caplog.text

    (bot / "main.py").write_text("print('datos privados')\n")
    result = await run_close(settings)
    assert result.error == "la salida del bot no es válida"


# ----------------------------------------------------------------------
# Vigilante
# ----------------------------------------------------------------------


def test_watcher_is_registered_on_monday_at_the_configured_hour(settings):
    assert SM1_CLOSE_WATCHER in WATCHERS and len(WATCHERS) == 13
    trigger = SM1_CLOSE_WATCHER.trigger(settings.model_copy(update={"sm1_close_hour": 10}), TZ)
    fire = trigger.get_next_fire_time(None, datetime(2027, 1, 7, 12, 0, tzinfo=TZ))
    assert (fire.weekday(), fire.hour, fire.minute) == (0, 10, 0)
    disabled = settings.model_copy(update={"sm1_close_enabled": False})
    assert SM1_CLOSE_WATCHER.trigger(disabled, TZ) is None


async def test_watcher_sends_once_and_stays_silent_without_bets(settings, monkeypatch):
    ctx = WatchContext(settings=settings, tz=TZ)
    report = validate_close(_output())

    async def fake_run(_settings, timeout=0):
        return sm1_close.CloseResult(report)

    monkeypatch.setattr(sm1_close, "run_close", fake_run)
    outcome = await _check_sm1_close(ctx, {}, NOW)
    assert len(outcome.alerts) == 1
    alert = outcome.alerts[0]
    updates = alert.commit_updates({})
    assert close_fingerprint(report) in json.loads(updates[SM1_CLOSE_STATE_KEY])

    again = await _check_sm1_close(ctx, updates, NOW)
    assert again.alerts == ()

    empty = validate_close(_output(jornada_resumen={"pase": None, "reales": None}, detalle=[]))

    async def fake_empty(_settings, timeout=0):
        return sm1_close.CloseResult(empty)

    monkeypatch.setattr(sm1_close, "run_close", fake_empty)
    assert (await _check_sm1_close(ctx, {}, NOW)).alerts == ()


async def test_watcher_sends_a_short_failure_notice(settings, monkeypatch):
    async def failing(_settings, timeout=0):
        return sm1_close.CloseResult(None, "el bot tardó más de 180 s")

    monkeypatch.setattr(sm1_close, "run_close", failing)
    outcome = await _check_sm1_close(WatchContext(settings=settings, tz=TZ), {}, NOW)
    assert len(outcome.alerts) == 1 and "tardó más de 180 s" in outcome.alerts[0].text

    async def crashing(_settings, timeout=0):
        raise RuntimeError("secreto")

    monkeypatch.setattr(sm1_close, "run_close", crashing)
    outcome = await _check_sm1_close(WatchContext(settings=settings, tz=TZ), {}, NOW)
    assert "fallo inesperado" in outcome.alerts[0].text and "secreto" not in outcome.alerts[0].text
