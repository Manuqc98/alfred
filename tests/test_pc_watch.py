"""Tests del vigilante del PC: comprobaciones locales y avance del estado, sin tocar el sistema."""

import asyncio
import os
from collections import namedtuple
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from alfred.system import pc_watch
from alfred.system.pc_watch import (
    Problem,
    advance_state,
    battery_problems,
    collect_problems,
    load_pc_watch_config,
    low_disks,
    parse_failed_units,
    stale_files,
)

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=ZoneInfo("Europe/Madrid"))
Usage = namedtuple("Usage", "total used free")
Battery = namedtuple("Battery", "percent secsleft power_plugged")


def _problem(key, title="Título", text="Texto"):
    return Problem(key=key, title=title, text=text)


def test_load_config_reads_yaml_and_tolerates_missing_or_invalid_files(tmp_path):
    path = tmp_path / "pc_watch.yaml"
    assert load_pc_watch_config(path) == {}

    path.write_text("disks:\n  - path: /\n    min_free_percent: 10\n")
    assert load_pc_watch_config(path) == {"disks": [{"path": "/", "min_free_percent": 10}]}

    path.write_text("- solo una lista\n")
    assert load_pc_watch_config(path) == {}
    path.write_text("disks: [sin cerrar\n")
    assert load_pc_watch_config(path) == {}


def test_repo_config_is_valid_and_only_uses_known_sections():
    config = load_pc_watch_config()

    assert set(config) <= {
        "systemd",
        "fresh_files",
        "disks",
        "battery",
        "memory",
        "timers",
        "restartable_units",
    }
    for rule in config.get("fresh_files", []):
        assert rule["name"] and rule["glob"] and rule["max_age_hours"] > 0
    for rule in config.get("disks", []):
        assert rule["path"] and 0 < rule["min_free_percent"] < 100


def test_parse_failed_units_names_each_unit_and_skips_ignored_ones():
    output = (
        "casper-md5check.service loaded failed failed casper-md5check Verify Live ISO\n"
        "● copia.timer loaded failed failed Copia semanal\n"
        "\n"
    )

    problems = parse_failed_units(output, "system", ignore=["casper-md5check.service"])

    assert problems == [
        Problem(
            key="unit:system:copia.timer",
            title="copia.timer (systemd de sistema)",
            text="copia.timer (systemd de sistema) ha fallado.",
        )
    ]
    assert parse_failed_units("alfred.service loaded failed failed Alfred", "user")[0].key == (
        "unit:user:alfred.service"
    )
    assert parse_failed_units("", "user") == []


def test_stale_files_use_the_newest_match_of_each_pattern(tmp_path):
    reports = tmp_path / "reports" / "2026_27"
    reports.mkdir(parents=True)
    for name, age_hours in (("dossier_1.html", 400), ("dossier_2.html", 100)):
        path = reports / name
        path.write_text("x")
        moment = NOW.timestamp() - age_hours * 3600
        os.utime(path, (moment, moment))
    pattern = str(tmp_path / "reports" / "**" / "dossier_*.html")

    assert stale_files([{"name": "Informe", "glob": pattern, "max_age_hours": 174}], NOW) == []
    assert stale_files([{"name": "Informe", "glob": pattern, "max_age_hours": 72}], NOW) == [
        Problem(
            key="fresh:Informe",
            title="Informe",
            text="Informe: sin novedades desde hace 4 días (límite: 3 días).",
        )
    ]
    missing = stale_files(
        [{"name": "Copia", "glob": str(tmp_path / "nada" / "*"), "max_age_hours": 24}], NOW
    )
    assert missing == [
        Problem(key="fresh:Copia", title="Copia", text="Copia: no aparece ningún fichero.")
    ]
    # Reglas incompletas: se ignoran en vez de avisar siempre
    assert stale_files([{"name": "Sin patrón"}, {"glob": pattern}], NOW) == []


def test_low_disks_report_missing_mounts_and_little_free_space(monkeypatch):
    monkeypatch.setattr(pc_watch.os.path, "ismount", lambda path: path != "/mnt/ausente")
    monkeypatch.setattr(
        pc_watch.shutil,
        "disk_usage",
        lambda path: Usage(1000 * 1024**3, 0, (50 if path == "/lleno" else 500) * 1024**3),
    )
    rules = [
        {"path": "/", "min_free_percent": 10},
        {"path": "/lleno", "min_free_percent": 10},
        {"path": "/mnt/ausente", "min_free_percent": 10},
    ]

    assert low_disks(rules) == [
        Problem(
            key="disk:/lleno",
            title="Disco /lleno",
            text="Disco /lleno: queda un 5 % libre (50 GB).",
        ),
        Problem(
            key="disk:/mnt/ausente",
            title="Disco /mnt/ausente",
            text="Disco /mnt/ausente: no está montado.",
        ),
    ]


def test_battery_alerts_only_when_unplugged(monkeypatch):
    readings = iter(
        [
            None,  # Sin batería: no se puede evaluar
            Battery(80.0, -1, None),
            Battery(99.3, -2, True),
            Battery(64.4, 5000, False),
            Battery(12.0, 900, False),
            Battery(12.0, 900, False),
        ]
    )
    monkeypatch.setattr(pc_watch.psutil, "sensors_battery", lambda: next(readings))
    rule = {"alert_when_unplugged": True, "min_percent": 20}

    assert battery_problems(rule) is None
    assert battery_problems(rule) is None
    assert battery_problems(rule) == []
    assert [p.key for p in battery_problems(rule)] == ["battery:unplugged"]
    low = battery_problems(rule)
    assert [p.key for p in low] == ["battery:unplugged", "battery:low"]
    assert low[0].text == "El portátil está funcionando con batería (12 %)."
    assert low[1].text == "Batería baja: queda un 12 %."
    assert [
        p.key for p in battery_problems({"alert_when_unplugged": False, "min_percent": 20})
    ] == ["battery:low"]


@pytest.mark.asyncio
async def test_collect_problems_runs_only_configured_checks_and_reports_unknown(monkeypatch):
    outputs = {"user": "alfred.service loaded failed failed Alfred\n", "system": None}
    asked = []

    async def fake_list(scope):
        asked.append(scope)
        return outputs[scope]

    monkeypatch.setattr(pc_watch, "_list_failed_units", fake_list)
    monkeypatch.setattr(pc_watch.psutil, "sensors_battery", lambda: None)
    monkeypatch.setattr(pc_watch.os.path, "ismount", lambda path: False)

    problems, unknown = await collect_problems(
        {
            "systemd": {"user": True, "system": True},
            "disks": [{"path": "/mnt/x", "min_free_percent": 10}],
            "battery": {"min_percent": 20},
        },
        NOW,
    )

    assert asked == ["user", "system"]
    assert set(problems) == {"unit:user:alfred.service", "disk:/mnt/x"}
    assert unknown == ("unit:system:", "battery:")

    asked.clear()
    assert await collect_problems({"systemd": {"user": False}}, NOW) == ({}, ())
    assert asked == []


@pytest.mark.asyncio
async def test_list_failed_units_builds_the_command_and_survives_failures(monkeypatch):
    commands = []

    class Process:
        def __init__(self, returncode=0, hang=False):
            self.returncode = returncode
            self.hang = hang
            self.killed = False
            self.waited = False

        async def communicate(self):
            if self.hang:
                await asyncio.sleep(60)
            return b"x.service loaded failed failed X\n", b""

        def kill(self):
            self.killed = True

        async def wait(self):
            self.waited = True

    processes = [Process(), Process(returncode=1), Process(hang=True)]

    async def fake_exec(*command, **kwargs):
        commands.append(command)
        if not processes:
            raise FileNotFoundError("systemctl")
        return processes.pop(0)

    hung = processes[2]
    monkeypatch.setattr(pc_watch.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(pc_watch, "SYSTEMCTL_TIMEOUT_SECONDS", 0.01)

    assert await pc_watch._list_failed_units("user") == "x.service loaded failed failed X\n"
    assert commands[0] == (
        "systemctl",
        "--user",
        "list-units",
        "--state=failed",
        "--no-legend",
        "--plain",
        "--type=service",
        "--type=timer",
    )
    assert await pc_watch._list_failed_units("system") is None  # Código de salida distinto de 0
    assert "--user" not in commands[1]
    assert await pc_watch._list_failed_units("system") is None  # Se cuelga: se mata
    assert hung.killed
    assert hung.waited
    assert await pc_watch._list_failed_units("system") is None  # systemctl no existe


@pytest.mark.asyncio
async def test_timer_problems_batches_same_scope_in_single_systemctl_call(monkeypatch):
    commands = []
    now = datetime(2026, 12, 27, 8, 0)
    fresh = int(now.timestamp()) - 300
    stale = int(now.timestamp()) - 48 * 3600

    class BatchProcess:
        returncode = 0

        async def communicate(self):
            body = (
                f"Id=a.timer\nActiveState=active\nLastTriggerUSec=@{fresh}\n\n"
                f"Id=b.timer\nActiveState=active\nLastTriggerUSec=@{stale}\n"
            )
            return body.encode(), b""

    async def fake_exec(*command, **kwargs):
        commands.append(command)
        return BatchProcess()

    monkeypatch.setattr(pc_watch.asyncio, "create_subprocess_exec", fake_exec)
    problems, unknown = await pc_watch.timer_problems(
        [
            {"unit": "a.timer", "scope": "user", "max_age_hours": 24},
            {"unit": "b.timer", "scope": "user", "max_age_hours": 24},
        ],
        now,
    )
    assert len(commands) == 1
    assert commands[0][-2:] == ("a.timer", "b.timer")
    assert unknown == []
    assert [p.key for p in problems] == ["timer:user:b.timer"]


def test_advance_state_alerts_on_the_second_check_and_reports_recovery():
    disk = _problem("disk:/", title="Disco /", text="Disco /: queda un 5 % libre (10 GB).")

    state, alerts, resolved = advance_state({}, {disk.key: disk})
    assert state == {"pending": {"disk:/": "Disco /"}, "active": {}}
    assert (alerts, resolved) == ([], [])

    state, alerts, resolved = advance_state(state, {disk.key: disk})
    assert state == {"pending": {}, "active": {"disk:/": "Disco /"}}
    assert (alerts, resolved) == ([disk], [])

    # Sigue igual: no se repite
    assert advance_state(state, {disk.key: disk}) == (state, [], [])

    state, alerts, resolved = advance_state(state, {})
    assert state == {"pending": {}, "active": {}}
    assert (alerts, resolved) == ([], ["Disco /"])


def test_advance_state_drops_blips_and_keeps_what_could_not_be_checked():
    blip = _problem("battery:unplugged", title="Portátil sin cargador")
    state, _, _ = advance_state({}, {blip.key: blip})

    # Desaparece antes de la segunda revisión: ni aviso ni «resuelto»
    assert advance_state(state, {}) == ({"pending": {}, "active": {}}, [], [])

    previous = {
        "pending": {"unit:system:a.service": "a.service (systemd de sistema)"},
        "active": {"unit:system:b.service": "b.service (systemd de sistema)", "disk:/": "Disco /"},
    }
    state, alerts, resolved = advance_state(previous, {}, unknown=("unit:system:",))

    assert state == {
        "pending": {"unit:system:a.service": "a.service (systemd de sistema)"},
        "active": {"unit:system:b.service": "b.service (systemd de sistema)"},
    }
    assert (alerts, resolved) == ([], ["Disco /"])


def test_versioned_template_is_valid_and_generic():
    """La configuración real es local; la plantilla versionada carga y no lleva rutas reales."""
    from alfred.config import get_config_path

    path = get_config_path("pc_watch.example.yaml")
    config = pc_watch.load_pc_watch_config(path)
    assert config["systemd"]["user"] and config["fresh_files"] and config["disks"]
    text = path.read_text(encoding="utf-8")
    assert "reposPersonales" not in text and "/mnt/backup" in text
