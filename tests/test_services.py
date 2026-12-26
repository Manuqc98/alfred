"""Reinicio de servicios de usuario desde /status y comprobaciones nuevas del PC (ADR-039)."""

from collections import namedtuple
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.gateway.callbacks import callback_query_handler
from alfred.gateway.commands import status_command
from alfred.system import pc_watch, services
from alfred.system.pc_watch import evaluate_timer, memory_problems, read_memory_pressure

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=ZoneInfo("Europe/Madrid"))
Mem = namedtuple("Mem", "total available")
Swap = namedtuple("Swap", "total percent")


def test_restartable_units_validates_names():
    config = {"restartable_units": ["ok.service", "ok.service", "x.timer", "../a.service", 7]}
    assert services.restartable_units(config) == ["ok.service"]
    assert services.restartable_units({"restartable_units": "nope"}) == []


async def test_restart_requires_listed_unit_and_reports_state(monkeypatch):
    monkeypatch.setattr(services, "restartable_units", lambda config=None: ["web.service"])
    calls = []

    async def runner(args):
        calls.append(list(args))
        return "active\n" if args[0] == "is-active" else ""

    state = await services.restart_user_unit("web.service", runner=runner, settle_seconds=0)
    assert state == "active"
    assert calls == [
        ["restart", "--no-block", "--", "web.service"],
        ["is-active", "--", "web.service"],
    ]
    for bad in ("otro.service", "web.service; rm", "-web.service"):
        with pytest.raises(ValueError):
            await services.restart_user_unit(bad, runner=runner, settle_seconds=0)


async def test_run_systemctl_uses_exec_without_shell(monkeypatch):
    seen = {}

    class Proc:
        returncode = 3

        async def communicate(self):
            return b"inactive\n", b""

    async def fake_exec(*argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return Proc()

    monkeypatch.setattr(services.asyncio, "create_subprocess_exec", fake_exec)
    assert await services.run_systemctl(["is-active", "--", "a.service"]) == "inactive"
    assert seen["argv"][:2] == ("systemctl", "--user")
    assert "shell" not in seen["kwargs"]
    assert await services.run_systemctl(["restart", "--no-block", "--", "a.service"]) is None


def test_memory_rules(monkeypatch, tmp_path):
    pressure = tmp_path / "memory"
    pressure.write_text("some avg10=1.00 avg60=25.50 avg300=3.00 total=1\nfull avg10=0 avg60=0\n")
    assert read_memory_pressure(pressure) == 25.5
    monkeypatch.setattr(pc_watch.psutil, "virtual_memory", lambda: Mem(100, 5))
    monkeypatch.setattr(pc_watch.psutil, "swap_memory", lambda: Swap(10, 90.0))
    rule = {"min_available_percent": 10, "max_swap_percent": 80, "max_pressure_avg60": 20}
    problems, unknown = memory_problems(rule, pressure)
    assert {p.key for p in problems} == {"mem:available", "mem:swap", "mem:pressure"}
    assert unknown == []
    _, unknown = memory_problems({"max_pressure_avg60": 20}, tmp_path / "missing")
    assert unknown == ["mem:pressure"]


def test_evaluate_timer():
    recent = f"ActiveState=active\nLastTriggerUSec=@{NOW.timestamp() - 3600:.0f}\n"
    old = f"ActiveState=active\nLastTriggerUSec=@{NOW.timestamp() - 72 * 3600:.0f}\n"
    assert evaluate_timer("a.timer", "user", 24, recent, NOW) == (None, True)
    problem, known = evaluate_timer("a.timer", "user", 24, old, NOW)
    assert known and problem and problem.key == "timer:user:a.timer"
    problem, _ = evaluate_timer("a.timer", "system", 24, "ActiveState=inactive\n", NOW)
    assert problem and "no está activo" in problem.text
    assert evaluate_timer(
        "a.timer", "user", 24, "ActiveState=active\nLastTriggerUSec=n/a", NOW
    ) == (
        None,
        False,
    )
    assert evaluate_timer("a.timer", "user", 24, None, NOW) == (None, False)


async def test_collect_problems_reports_unknown_timers(monkeypatch):
    async def fake_show(unit, scope):
        return None

    monkeypatch.setattr(pc_watch, "_show_timer", fake_show)
    _, unknown = await pc_watch.collect_problems(
        {"timers": [{"unit": "a.timer", "scope": "user", "max_age_hours": 5}, {"unit": "bad"}]},
        NOW,
    )
    assert unknown == ("timer:user:a.timer",)


async def test_status_shows_folio_and_service_buttons(monkeypatch):
    monkeypatch.setattr("alfred.gateway.commands.restartable_units", lambda: ["web.service"])
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    mcp = MagicMock()
    mcp.get_tools.return_value = []
    mcp.is_connected.return_value = False
    context = MagicMock()
    context.bot_data = {"mcp_manager": mcp, "obsidian_port": 59999}
    await status_command(update, context)
    text = update.message.reply_text.call_args[0][0]
    assert "Folio:</b> 🔴 sin conexión" in text
    markup = update.message.reply_text.call_args.kwargs["reply_markup"]
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "sys_folio" in data and "svc:menu" in data


def _callback(data):
    update = MagicMock()
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    return update


async def test_folio_button_forces_reconnect_and_probes():
    mcp = MagicMock()
    mcp.reconnect_server = AsyncMock(return_value=True)
    mcp.call_json = AsyncMock(return_value={"imports": []})
    context = MagicMock()
    context.bot_data = {"mcp_manager": mcp}
    update = _callback("sys_folio")
    await callback_query_handler(update, context)
    mcp.reconnect_server.assert_awaited_once_with("folio", force=True)
    mcp.call_json.assert_awaited_once_with("ledger_import_status", {"limit": 1})
    assert "Folio conectado" in update.callback_query.edit_message_text.await_args[0][0]


async def test_service_buttons_two_taps(monkeypatch):
    monkeypatch.setattr(services, "restartable_units", lambda config=None: ["web.service"])
    restart = AsyncMock(return_value="active")
    monkeypatch.setattr(services, "restart_user_unit", restart)
    context = MagicMock()
    context.bot_data = {}

    menu = _callback("svc:menu")
    await callback_query_handler(menu, context)
    kb = menu.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "svc:ask:web.service"

    ask = _callback("svc:ask:web.service")
    await callback_query_handler(ask, context)
    kb = ask.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "svc:go:web.service"
    restart.assert_not_awaited()

    unknown = _callback("svc:ask:otro.service")
    await callback_query_handler(unknown, context)
    assert "ya no está" in unknown.callback_query.edit_message_text.await_args[0][0]

    go = _callback("svc:go:web.service")
    await callback_query_handler(go, context)
    restart.assert_awaited_once_with("web.service")
    assert "active" in go.callback_query.edit_message_text.await_args[0][0]


def test_memory_problems_alert_only_on_second_consecutive_check(monkeypatch):
    from alfred.proactivity.watchers import PC_WATCH_STATE_KEY, evaluate_pc_watch

    monkeypatch.setattr(pc_watch.psutil, "virtual_memory", lambda: Mem(100, 5))
    problems, unknown = memory_problems({"min_available_percent": 10})
    current = {p.key: p for p in problems}

    first = evaluate_pc_watch({}, current, unknown)
    assert first.alerts == ()
    assert PC_WATCH_STATE_KEY in first.state_updates

    second = evaluate_pc_watch(first.state_updates, current, unknown)
    assert len(second.alerts) == 1
    assert "RAM disponible" in second.alerts[0].text


async def test_status_hides_service_button_when_restartable_list_is_empty(monkeypatch):
    monkeypatch.setattr("alfred.gateway.commands.restartable_units", lambda: [])
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    mcp = MagicMock()
    mcp.get_tools.return_value = []
    mcp.is_connected.return_value = True
    context = MagicMock()
    context.bot_data = {"mcp_manager": mcp, "obsidian_port": 59999}
    await status_command(update, context)
    markup = update.message.reply_text.call_args.kwargs["reply_markup"]
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "svc:menu" not in data


async def test_svc_go_rereads_yaml_and_rejects_removed_or_invalid_units(tmp_path, monkeypatch):
    yaml_file = tmp_path / "pc_watch.yaml"
    yaml_file.write_text("restartable_units:\n  - web.service\n", encoding="utf-8")
    monkeypatch.setattr(pc_watch, "get_config_path", lambda _name: yaml_file)
    runner = AsyncMock(return_value="active")
    monkeypatch.setattr(services, "run_systemctl", runner)
    context = MagicMock()
    context.bot_data = {}

    # Se retira del YAML antes de pulsar svc:go
    yaml_file.write_text("restartable_units: []\n", encoding="utf-8")
    for payload in ("svc:go:web.service", "svc:go:../mal.service", "svc:go:web.timer"):
        update = _callback(payload)
        await callback_query_handler(update, context)
        assert "ya no está" in update.callback_query.edit_message_text.await_args[0][0]
    runner.assert_not_awaited()


def test_evaluate_timer_parses_systemd_255_calendar_timestamp():
    """En systemd 255 `systemctl show --timestamp=unix` devuelve fecha legible en LastTriggerUSec."""
    stale_utc = "ActiveState=active\nLastTriggerUSec=Wed 2026-12-23 10:00:00 UTC\n"
    problem, known = evaluate_timer("a.timer", "user", 24, stale_utc, NOW)
    assert known is True
    assert problem is not None and problem.key == "timer:user:a.timer"

    recent_utc = "ActiveState=active\nLastTriggerUSec=Sat 2026-12-26 10:30:00 UTC\n"
    assert evaluate_timer("a.timer", "user", 24, recent_utc, NOW) == (None, True)
