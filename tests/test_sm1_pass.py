"""Tests del pase del sábado de la SM1 (ADR-032): contrato v1, formato y ejecución del bot."""

import json
import logging
import os
import sys
import textwrap
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from alfred.config import Settings
from alfred.proactivity.sm1_pass import (
    MAX_STDOUT_BYTES,
    format_failure,
    format_pass,
    is_enabled,
    parse_pass_output,
    report_signature,
    run_pass,
    subprocess_env,
    validate_report,
)

TZ = ZoneInfo("Europe/Madrid")


def _bet(**overrides):
    bet = {
        "partido": "Cv Teruel – CV <Almería>",
        "inicio": "2026-11-21T17:30:00+00:00",
        "seleccion": "Cv Teruel",
        "casa": "winamax.es",
        "cuota": 1.62,
        "prob": 0.7,
        "ev": 0.134,
        "stake_eur": 10,
        "motivo": "Favorito del modelo\ny del mercado",
    }
    bet.update(overrides)
    return bet


def _output(**overrides):
    data = {
        "version": 1,
        "jornada": 11,
        "generado": "2026-11-21T09:00:00Z",
        "apuestas": [_bet()],
        "combinada": {
            "patas": [
                {"partido": "A – B", "seleccion": "A", "cuota": 1.3},
                {"partido": "C – D", "seleccion": "D", "cuota": 1.35},
            ],
            "cuota": 1.755,
            "prob": 0.62,
            "ev": 0.088,
            "stake_eur": 10,
        },
        "descartes": [{"partido": "E – F", "motivo": "Sin ventaja"}, "no vale", {"motivo": "x"}],
        "avisos": ["Faltan cuotas de 1 partido", 3, ""],
    }
    data.update(overrides)
    return data


@pytest.fixture
def settings(tmp_path):
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123456789,
        database_path=tmp_path / "t.db",
        sm1_prematch_dir=str(tmp_path / "cuotas"),
        sm1_bot_dir=str(tmp_path / "bot"),
    )


def test_enabled_needs_the_bot_and_the_snapshot_folder(settings):
    assert is_enabled(settings)
    assert not is_enabled(settings.model_copy(update={"sm1_bot_dir": " "}))
    assert not is_enabled(settings.model_copy(update={"sm1_prematch_dir": ""}))


def test_valid_output_is_cleaned():
    report = validate_report(_output())
    assert report is not None
    assert report.jornada == "11"
    assert report.apuestas[0].motivo == "Favorito del modelo y del mercado"
    assert report.combinada and len(report.combinada.patas) == 2
    assert report.descartes == (("E – F", "Sin ventaja"),)
    assert report.avisos == ("Faltan cuotas de 1 partido", "3")


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"jornada": None},
        {"apuestas": "ninguna"},
        {"apuestas": [_bet(cuota=1.0)]},
        {"apuestas": [_bet(prob=1.4)]},
        {"apuestas": [_bet(stake_eur=True)]},
        {"apuestas": [_bet(ev=float("nan"))]},
        {"apuestas": [_bet(partido="")]},
        {"combinada": {"patas": [{"partido": "A", "seleccion": "A"}], "cuota": 2}},
        {"combinada": "sí"},
    ],
)
def test_contract_violations_reject_the_whole_output(overrides):
    assert validate_report(_output(**overrides)) is None


def test_output_is_read_from_stdout_even_with_a_log_line_before():
    raw = json.dumps(_output()).encode()
    assert parse_pass_output(raw) is not None
    assert parse_pass_output(b"Cargando modelo...\n" + raw + b"\n") is not None
    assert parse_pass_output(b"\xff\xfe") is None
    assert parse_pass_output(b"no es json") is None
    assert parse_pass_output(b" " * (MAX_STDOUT_BYTES + 1)) is None


def test_format_escapes_and_shows_everything():
    report = validate_report(_output())
    assert report is not None
    text = format_pass(report, TZ)
    lines = text.splitlines()
    assert lines[0] == "🏐 <b>SM1 · Pase del sábado</b> (jornada 11)"
    assert lines[1] == "💶 <b>Apuestas</b> (1, 10 € en total):"
    assert lines[2] == "• <b>Cv Teruel</b> — Cv Teruel – CV &lt;Almería&gt; · sáb 18:30"
    assert lines[3] == "   1,62 en Winamax · prob 70,0 % · EV +13,4 % · 10 €"
    assert "🔗 <b>Combinada</b>: A (A – B) + D (C – D) · 1,75" in text
    assert "• E – F: Sin ventaja" in text and "⚠️ Faltan cuotas de 1 partido" in text
    assert lines[-1].startswith("<i>Lo calcula tu bot")

    empty = validate_report(_output(apuestas=[], combinada=None, descartes=[], avisos=[]))
    assert empty is not None
    assert "Sin apuestas" in format_pass(empty, TZ)
    assert format_failure("x <y>").endswith("calcular las apuestas: x &lt;y&gt;.")


def test_signature_only_changes_with_what_is_bet():
    base = validate_report(_output())
    same = validate_report(_output(avisos=[], descartes=[]))
    other_price = validate_report(_output(apuestas=[_bet(cuota=1.7)]))
    other_house = validate_report(_output(apuestas=[_bet(casa="1xbet")]))
    assert base and same and other_price and other_house
    assert report_signature(base) == report_signature(same)
    assert report_signature(base) != report_signature(other_price)
    assert report_signature(base) != report_signature(other_house)


def test_subprocess_env_is_minimal(settings):
    env = subprocess_env(
        settings,
        {"PATH": "/bin", "HOME": "/home/u", "TELEGRAM_BOT_TOKEN": "secreto", "GEMINI_API_KEY": "x"},
    )
    assert env == {
        "PATH": "/bin",
        "HOME": "/home/u",
        "TZ": "Europe/Madrid",
        "SM1_PREMATCH_DIR": settings.sm1_prematch_dir,
    }


# ----------------------------------------------------------------------
# Ejecución con un bot falso (subproceso local, sin red)
# ----------------------------------------------------------------------


def _fake_bot(settings: Settings, body: str) -> Path:
    bot = Path(settings.sm1_bot_dir)
    (bot / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, bot / ".venv" / "bin" / "python")
    (bot / "main.py").write_text(textwrap.dedent(body), encoding="utf-8")
    return bot


async def test_run_pass_reads_the_bot_json_with_a_minimal_env(settings, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secreto-de-alfred")
    output = json.dumps(_output(avisos=[]))
    _fake_bot(
        settings,
        f"""
        import json, os, sys
        assert sys.argv[1:] == ["--pase-sabado"]
        assert "TELEGRAM_BOT_TOKEN" not in os.environ
        assert os.environ["SM1_PREMATCH_DIR"].endswith("cuotas")
        assert os.path.basename(os.getcwd()) == "bot"
        print("arrancando", file=sys.stderr)
        data = json.loads({output!r})
        data["avisos"] = [os.environ["TZ"]]
        print(json.dumps(data))
        """,
    )
    result = await run_pass(settings)
    assert result.error == "" and result.report is not None
    assert result.report.avisos == ("Europe/Madrid",)


async def test_run_pass_reports_exit_code_bad_output_and_timeout(settings, caplog):
    bot = _fake_bot(settings, "import sys\nprint('datos privados')\nsys.exit(3)\n")
    with caplog.at_level(logging.INFO):
        result = await run_pass(settings)
    assert result.report is None and result.error == "el bot terminó con el código 3"
    assert "datos privados" not in caplog.text

    (bot / "main.py").write_text("print('datos privados')\n", encoding="utf-8")
    with caplog.at_level(logging.INFO):
        result = await run_pass(settings)
    assert result.error == "la salida del bot no es válida" and "datos privados" not in caplog.text

    (bot / "main.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    result = await run_pass(settings, timeout=0.15)
    assert result.error == "el bot tardó más de 0 s"


async def test_run_pass_without_the_bot(settings):
    result = await run_pass(settings)
    assert result.report is None and "SM1_BOT_DIR" in result.error


# ----------------------------------------------------------------------
# Revisión de seguridad: grupo de procesos, tope de salida y cancelación
# ----------------------------------------------------------------------

_SPAWNS_A_CHILD = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open(os.path.join(os.getcwd(), "pids"), "w").write(f"{os.getpid()} {child.pid}")
{tail}
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().split(")")[-1].split()[0] != "Z"
    except FileNotFoundError:
        return False


async def _wait_dead(pids, seconds: float = 3.0) -> bool:
    import asyncio

    for _ in range(int(seconds / 0.02)):
        if not any(_alive(pid) for pid in pids):
            return True
        await asyncio.sleep(0.02)
    return False


def _pids(bot: Path):
    return [int(x) for x in (bot / "pids").read_text().split()]


async def test_timeout_kills_the_bot_and_what_it_launched(settings):
    bot = _fake_bot(settings, _SPAWNS_A_CHILD.replace("{tail}", "time.sleep(60)"))
    result = await run_pass(settings, timeout=0.35)
    assert result.error.startswith("el bot tardó más de ")
    assert await _wait_dead(_pids(bot))


async def test_huge_output_stops_reading_and_kills_the_group(settings):
    tail = "sys.stdout.write('x' * (1024 * 1024)); sys.stdout.flush(); time.sleep(60)"
    bot = _fake_bot(settings, _SPAWNS_A_CHILD.replace("{tail}", tail))
    result = await run_pass(settings, timeout=20)
    assert result.report is None and result.error == "la salida del bot es demasiado grande"
    assert await _wait_dead(_pids(bot))


async def test_cancelling_the_task_kills_the_group(settings):
    import asyncio

    bot = _fake_bot(settings, _SPAWNS_A_CHILD.replace("{tail}", "time.sleep(60)"))
    task = asyncio.create_task(run_pass(settings, timeout=60))
    for _ in range(100):
        if (bot / "pids").exists() and (bot / "pids").read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _wait_dead(_pids(bot))
