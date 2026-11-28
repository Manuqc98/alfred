"""Tests puros de los vigilantes y pruebas del ejecutor único en ProactivityEngine (ADR-027).

Cada escenario de dominio se prueba en un test independiente y sin `mock_app`, `bot_data` ni
SQLite. El ejecutor único (`ProactivityEngine.run_watcher`), la entrega segura y la carrera con
«Hecho» se prueban una sola vez.
"""

import json
import logging
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import SecretStr
from telegram.constants import ParseMode

from alfred.config import Settings
from alfred.mcp.client import MCPToolError
from alfred.memory.db import get_state, init_db
from alfred.memory.longterm import LongTermMemory
from alfred.proactivity.briefing_data import UnreadEmail
from alfred.proactivity.due_dates import DONE
from alfred.proactivity.engine import ProactivityEngine
from alfred.proactivity.heartbeat import (
    HEARTBEAT_RECENT_KEY,
    HEARTBEAT_SEEN_IDS_KEY,
    evaluate_heartbeat_custom,
    evaluate_heartbeat_email_only,
)
from alfred.proactivity.sm1_odds import Sm1Alert
from alfred.proactivity.watch import (
    WatchAlert,
    WatchContext,
    Watcher,
    WatchOutcome,
    dump_json,
    load_int,
    load_json_dict,
    load_json_list,
)
from alfred.proactivity.watchers import (
    DUE_DATES_STATE_KEY,
    DUE_DATES_WATCHER,
    PC_WATCH_STATE_KEY,
    SM1_ODDS_STATE_KEY,
    TERMO_DOWN_SINCE_KEY,
    TERMO_LAST_ALERT_KEY,
    TERMO_OFF_WARNED_STATE,
    TERMO_WATCHER,
    TRADEANDO_DOWN_SINCE_KEY,
    TRADEANDO_PENDING_KEY,
    TRADEANDO_WATCHER,
    WATCHERS,
    build_sm1_outcome,
    evaluate_due_dates,
    evaluate_pc_watch,
    evaluate_termo_down,
    evaluate_termo_status,
    evaluate_tradeando_health,
)
from alfred.system.pc_watch import Problem

TZ = ZoneInfo("Europe/Madrid")


# ----------------------------------------------------------------------
# Helpers de estado y corrupción
# ----------------------------------------------------------------------


def test_load_json_dict_recovers_from_missing_corrupt_or_non_dict():
    assert load_json_dict(None) == {}
    assert load_json_dict("no-es-json") == {}
    assert load_json_dict("[1, 2, 3]") == {}
    assert load_json_dict('{"a": 1}') == {"a": 1}


def test_load_json_list_and_load_int_recover_from_corrupted_values():
    assert load_json_list(None) == []
    assert load_json_list("{corrupto") == []
    assert load_json_list('{"a": 1}') == []
    assert load_json_list('["x"]') == ["x"]

    assert load_int(None) == 0
    assert load_int("abc", default=5) == 5
    assert load_int("42") == 42


# ----------------------------------------------------------------------
# Vigilante del termo (puro)
# ----------------------------------------------------------------------


def test_termo_down_alerts_only_once():
    now = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)
    first = evaluate_termo_down({}, now)
    assert len(first.alerts) == 1
    assert "no responde" in first.alerts[0].text
    assert first.alerts[0].commit_updates({}) == {TERMO_DOWN_SINCE_KEY: now.isoformat()}

    second = evaluate_termo_down({TERMO_DOWN_SINCE_KEY: now.isoformat()}, now)
    assert second == WatchOutcome()


def test_termo_status_clears_down_and_off_state_on_recovery():
    now = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)
    state = {TERMO_DOWN_SINCE_KEY: now.isoformat(), TERMO_OFF_WARNED_STATE: "2026-11-20"}
    outcome = evaluate_termo_status(
        state, {"modo": "auto", "alertas": [], "ultima_alerta_id": 0}, now, TZ
    )
    assert outcome.alerts == ()
    assert outcome.state_updates == {TERMO_DOWN_SINCE_KEY: "", TERMO_OFF_WARNED_STATE: ""}


def test_termo_status_marks_only_resolved_incidents_and_escapes_html():
    now = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)
    ts = (now - timedelta(minutes=10)).isoformat()
    status = {
        "modo": "auto",
        "alertas": [
            {"id": 1, "ts": ts, "mensaje": "Fallo <A>", "resuelta": True},
            {"id": 2, "ts": ts, "mensaje": "Fallo B", "resuelta": False},
            {"id": 3, "ts": ts, "mensaje": "Puntual", "resuelta": None},
        ],
        "ultima_alerta_id": 3,
    }
    outcome = evaluate_termo_status({}, status, now, TZ)
    assert len(outcome.alerts) == 1
    lines = outcome.alerts[0].text.splitlines()
    assert "Fallo &lt;A&gt; ✅ Ya resuelto." in lines[1]
    assert "resuelto" not in lines[2]
    assert "resuelto" not in lines[3]
    assert outcome.alerts[0].commit_updates({}) == {TERMO_LAST_ALERT_KEY: "3"}


def test_termo_status_first_run_skips_old_alerts_and_advances_id():
    now = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)
    old_ts = (now - timedelta(days=3)).isoformat()
    status = {
        "modo": "auto",
        "alertas": [{"id": 9, "ts": old_ts, "mensaje": "Vieja"}],
        "ultima_alerta_id": 9,
    }
    outcome = evaluate_termo_status({TERMO_LAST_ALERT_KEY: "corrupto"}, status, now, TZ)
    assert outcome.alerts == ()
    assert outcome.state_updates == {TERMO_LAST_ALERT_KEY: "9"}


def test_termo_status_emits_off_warning_and_alerts_with_independent_commits():
    now = datetime(2026, 11, 21, 21, 15, tzinfo=TZ)
    status = {
        "modo": "off",
        "modo_hasta": "2026-11-23T12:00:00+01:00",
        "ventanas": [
            {
                "tramo": "ducha 10:00",
                "inicio": "2026-11-22T06:45:00+01:00",
                "fin": "2026-11-22T10:00:00+01:00",
            }
        ],
        "alertas": [{"id": 5, "ts": now.isoformat(), "mensaje": "Error"}],
        "ultima_alerta_id": 5,
    }
    outcome = evaluate_termo_status({}, status, now, TZ)
    assert len(outcome.alerts) == 2
    assert outcome.alerts[0].commit_updates({}) == {TERMO_OFF_WARNED_STATE: "2026-11-21"}
    assert outcome.alerts[1].commit_updates({}) == {TERMO_LAST_ALERT_KEY: "5"}


# ----------------------------------------------------------------------
# Vigilante de Tradeando (puro)
# ----------------------------------------------------------------------


def test_tradeando_first_failure_only_marks_pending():
    now = datetime(2026, 11, 21, 16, 0, tzinfo=TZ)
    outcome = evaluate_tradeando_health(
        {}, {"alert": True, "ok": False, "problem": "Sin latido"}, now
    )
    assert outcome.alerts == ()
    assert outcome.state_updates == {TRADEANDO_PENDING_KEY: now.isoformat()}


def test_tradeando_second_failure_alerts_and_clears_pending_only_on_send():
    now = datetime(2026, 11, 21, 16, 5, tzinfo=TZ)
    state = {TRADEANDO_PENDING_KEY: "2026-11-21T16:00:00+01:00"}
    outcome = evaluate_tradeando_health(
        state, {"alert": True, "ok": False, "problem": "Sin <latido>"}, now
    )
    assert outcome.state_updates == {}
    assert len(outcome.alerts) == 1
    assert "Sin &lt;latido&gt;" in outcome.alerts[0].text
    assert outcome.alerts[0].commit_updates(state) == {
        TRADEANDO_DOWN_SINCE_KEY: now.isoformat(),
        TRADEANDO_PENDING_KEY: "",
    }


def test_tradeando_blip_clears_pending_without_alerting():
    now = datetime(2026, 11, 21, 16, 5, tzinfo=TZ)
    outcome = evaluate_tradeando_health(
        {TRADEANDO_PENDING_KEY: "2026-11-21T16:00:00+01:00"},
        {"alert": False, "ok": True},
        now,
    )
    assert outcome.alerts == ()
    assert outcome.state_updates == {TRADEANDO_PENDING_KEY: ""}


def test_tradeando_recovery_alerts_and_session_end_stays_silent():
    now = datetime(2026, 11, 21, 16, 15, tzinfo=TZ)
    down = {TRADEANDO_DOWN_SINCE_KEY: "2026-11-21T16:05:00+01:00"}

    # Fin de sesión sin recuperarse: no avisa
    assert evaluate_tradeando_health(down, {"alert": False, "ok": False}, now).alerts == ()

    # Recuperación real: avisa y limpia down_since tras enviar
    rec = evaluate_tradeando_health(down, {"alert": False, "ok": True}, now)
    assert len(rec.alerts) == 1 and "Vuelve a funcionar" in rec.alerts[0].text
    assert rec.alerts[0].commit_updates(down) == {TRADEANDO_DOWN_SINCE_KEY: ""}


def test_tradeando_resets_previous_day_and_corrupted_down_since():
    now = datetime(2026, 11, 21, 16, 0, tzinfo=TZ)
    yesterday = (now - timedelta(days=1)).isoformat()

    day_roll = evaluate_tradeando_health(
        {TRADEANDO_DOWN_SINCE_KEY: yesterday, TRADEANDO_PENDING_KEY: yesterday},
        {"alert": True, "ok": False, "problem": "No arrancó"},
        now,
    )
    assert day_roll.state_updates == {TRADEANDO_DOWN_SINCE_KEY: ""}
    assert len(day_roll.alerts) == 1

    corrupt = evaluate_tradeando_health(
        {TRADEANDO_DOWN_SINCE_KEY: "no-iso"}, {"alert": False, "ok": True}, now
    )
    assert corrupt.alerts == ()
    assert corrupt.state_updates == {TRADEANDO_DOWN_SINCE_KEY: ""}


# ----------------------------------------------------------------------
# Vencimientos (puro)
# ----------------------------------------------------------------------


def test_due_dates_builds_buttons_deduplicates_lines_and_prunes_old():
    today = date(2026, 11, 13)
    note = "- 2026-11-20 | Seguro <A>\n- 2026-11-14 | Impuesto B\n- 2026-11-14 | Impuesto B\n"
    initial = {DUE_DATES_STATE_KEY: dump_json({"2025-01-01|Antiguo": 0})}
    outcome = evaluate_due_dates(note, initial, today)

    assert outcome.state_updates == {DUE_DATES_STATE_KEY: "{}"}
    assert len(outcome.alerts) == 2
    assert "Seguro &lt;A&gt;" in outcome.alerts[0].text
    assert outcome.alerts[0].buttons[0][0][0] == "✅ Hecho"
    assert outcome.alerts[0].redact_record is True

    # El commit del segundo aviso solo guarda su propia clave sobre el estado vigente
    committed = outcome.alerts[1].commit_updates({DUE_DATES_STATE_KEY: "{}"})
    assert load_json_dict(committed[DUE_DATES_STATE_KEY]) == {"2026-11-14|Impuesto B": 1}


def test_due_dates_recovers_from_corrupted_state():
    outcome = evaluate_due_dates(
        "- 2026-11-14 | C", {DUE_DATES_STATE_KEY: "{mal"}, date(2026, 11, 13)
    )
    assert len(outcome.alerts) == 1
    assert outcome.state_updates == {DUE_DATES_STATE_KEY: "{}"}


# ----------------------------------------------------------------------
# Vigilante del PC (puro)
# ----------------------------------------------------------------------


def test_pc_watch_first_sighting_is_silent_and_recovers_from_corrupted_state():
    disk = Problem(key="disk:/data", title="Disco /data", text="Disco /data: queda 4 %.")
    outcome = evaluate_pc_watch({PC_WATCH_STATE_KEY: "{corrupto"}, {"disk:/data": disk})
    assert outcome.alerts == ()
    assert load_json_dict(outcome.state_updates[PC_WATCH_STATE_KEY]) == {
        "active": {},
        "pending": {"disk:/data": "Disco /data"},
    }


def test_pc_watch_second_sighting_commits_state_only_on_send():
    disk = Problem(key="disk:/data", title="Disco /data", text="Disco /data: queda <4> %.")
    pending_state = {
        PC_WATCH_STATE_KEY: dump_json({"active": {}, "pending": {"disk:/data": "Disco /data"}})
    }
    outcome = evaluate_pc_watch(pending_state, {"disk:/data": disk})
    assert outcome.state_updates == {}
    assert len(outcome.alerts) == 1
    assert "queda &lt;4&gt; %." in outcome.alerts[0].text
    committed = outcome.alerts[0].commit_updates(pending_state)
    assert load_json_dict(committed[PC_WATCH_STATE_KEY]) == {
        "active": {"disk:/data": "Disco /data"},
        "pending": {},
    }


def test_pc_watch_preserves_unknown_checks_and_formats_resolved():
    active_state = {
        PC_WATCH_STATE_KEY: dump_json(
            {
                "active": {"disk:/data": "Disco /data", "unit:system:a.service": "a.service"},
                "pending": {},
            }
        )
    }
    outcome = evaluate_pc_watch(active_state, {}, unknown=("unit:system:",))
    assert len(outcome.alerts) == 1
    assert "✅ Resuelto: Disco /data" in outcome.alerts[0].text
    assert "a.service" not in outcome.alerts[0].text
    committed = outcome.alerts[0].commit_updates(active_state)
    assert load_json_dict(committed[PC_WATCH_STATE_KEY])["active"] == {
        "unit:system:a.service": "a.service"
    }


# ----------------------------------------------------------------------
# SM1 (puro: commit aviso a aviso)
# ----------------------------------------------------------------------


def test_sm1_outcome_separates_base_state_from_per_bookmaker_commit():
    now = datetime(2026, 11, 21, 9, 0, tzinfo=TZ)
    working = {"jornada": "6:2026", "last_check": now.isoformat(), "notified": {}}
    alerts = [
        Sm1Alert("<b>Winamax</b>", bookmaker="winamax.es"),
        Sm1Alert("<b>1xBet</b>", bookmaker="1xbet"),
    ]
    outcome = build_sm1_outcome(working, alerts, now)

    base = load_json_dict(outcome.state_updates[SM1_ODDS_STATE_KEY])
    assert base["last_check"] == now.isoformat() and base["notified"] == {}

    after_second_only = outcome.alerts[1].commit_updates(outcome.state_updates)
    saved = load_json_dict(after_second_only[SM1_ODDS_STATE_KEY])
    assert list(saved["notified"].keys()) == ["1xbet"]


# ----------------------------------------------------------------------
# Heartbeat (puro)
# ----------------------------------------------------------------------


def _sample_emails():
    return [
        UnreadEmail(
            uid="m1",
            id="m1",
            thread_id="t1",
            sender="Banco",
            subject="Pago",
            date="hoy",
            snippet="x",
        ),
        UnreadEmail(
            uid="m2",
            id="m2",
            thread_id="t2",
            sender="Shop",
            subject="Promo",
            date="hoy",
            snippet="y",
        ),
    ]


def test_heartbeat_email_invalid_json_marks_nothing_seen():
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    outcome, valid = evaluate_heartbeat_email_only([], [], _sample_emails(), "no json", now)
    assert not valid and outcome == WatchOutcome()


def test_heartbeat_email_empty_picks_marks_seen_silently():
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    outcome, valid = evaluate_heartbeat_email_only(
        [], [], _sample_emails(), json.dumps({"notificar": []}), now
    )
    assert valid and outcome.alerts == ()
    assert load_json_list(outcome.state_updates[HEARTBEAT_SEEN_IDS_KEY]) == ["m1", "m2"]


def test_heartbeat_email_picks_commit_seen_and_recent_cap_on_send():
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    outcome, valid = evaluate_heartbeat_email_only(
        [],
        ["1", "2", "3"],
        _sample_emails(),
        json.dumps({"notificar": [{"id": "m1", "motivo": "Pagar hoy"}]}),
        now,
    )
    assert valid and outcome.state_updates == {}
    assert len(outcome.alerts) == 1 and outcome.alerts[0].fmt == "markdown"
    committed = outcome.alerts[0].commit_updates({})
    assert load_json_list(committed[HEARTBEAT_SEEN_IDS_KEY]) == ["m1", "m2"]
    recent = load_json_list(committed[HEARTBEAT_RECENT_KEY])
    assert len(recent) == 3 and "Pago" in recent[-1]


def test_heartbeat_custom_commits_seen_and_recent_on_send():
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    outcome = evaluate_heartbeat_custom([], [], _sample_emails(), "Nota urgente", now)
    assert outcome.state_updates == {}
    assert len(outcome.alerts) == 1 and outcome.alerts[0].fmt == "markdown"
    committed = outcome.alerts[0].commit_updates({})
    assert load_json_list(committed[HEARTBEAT_SEEN_IDS_KEY]) == ["m1", "m2"]


# ----------------------------------------------------------------------
# Ejecutor único (`ProactivityEngine.run_watcher`), carreras y privacidad
# ----------------------------------------------------------------------


@pytest.fixture
async def runner_env(tmp_path):
    db_file = tmp_path / "watchers.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123456789,
        database_path=db_file,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
    )
    app = MagicMock()
    app.bot = MagicMock()
    app.bot.send_message = AsyncMock()
    orchestrator = MagicMock()
    orchestrator.record_proactive_message = AsyncMock()
    orchestrator.redact = MagicMock(side_effect=lambda text: text.replace("SECRETO", "[REDACTED]"))
    mcp = MagicMock()
    mcp.has_tool = MagicMock(side_effect=lambda name: name == "tool_ok")
    app.bot_data = {
        "allowed_user_id": 123456789,
        "alfred_tone": "jarvis",
        "is_sleeping": False,
        "orchestrator": orchestrator,
        "mcp_manager": mcp,
    }
    return app, settings


@pytest.mark.parametrize(
    ("setup_case", "now"),
    [
        ("no_user", datetime(2026, 11, 21, 12, 0, tzinfo=TZ)),
        ("sleeping", datetime(2026, 11, 21, 12, 0, tzinfo=TZ)),
        ("disabled_trigger", datetime(2026, 11, 21, 12, 0, tzinfo=TZ)),
        ("missing_tool", datetime(2026, 11, 21, 12, 0, tzinfo=TZ)),
        ("quiet_hours", datetime(2026, 11, 21, 23, 30, tzinfo=TZ)),
    ],
)
@pytest.mark.asyncio
async def test_runner_prologue_blocks_watcher(runner_env, setup_case, now):
    app, settings = runner_env
    called = False

    async def check(_ctx: WatchContext, _state, _now):
        nonlocal called
        called = True
        return WatchOutcome()

    trigger_enabled = setup_case != "disabled_trigger"
    if setup_case == "no_user":
        app.bot_data["allowed_user_id"] = None
    elif setup_case == "sleeping":
        app.bot_data["is_sleeping"] = True
    elif setup_case == "missing_tool":
        app.bot_data["mcp_manager"].has_tool = MagicMock(return_value=False)

    watcher = Watcher(
        id="dummy",
        name="Dummy",
        state_keys=("dummy_key",),
        trigger=lambda _s, tz: IntervalTrigger(minutes=5, timezone=tz) if trigger_enabled else None,
        check=check,
        required_mcp_tools=frozenset({"tool_ok"}),
        run_while_sleeping=False,
        respects_quiet_hours=True,
    )
    engine = ProactivityEngine(app, settings, watchers=(watcher,))
    assert await engine.run_watcher(watcher, now=now) == []
    assert not called


@pytest.mark.asyncio
async def test_runner_commits_base_and_per_alert_state_with_buttons_and_redaction(runner_env):
    app, settings = runner_env

    def append_item(item: str):
        def _commit(state):
            items = load_json_list(state.get("items"))
            items.append(item)
            return {"items": dump_json(items)}

        return _commit

    async def check(_ctx: WatchContext, _state, _now):
        return WatchOutcome(
            state_updates={"base": "guardado"},
            alerts=(
                WatchAlert(
                    text="<b>Aviso 1</b> SECRETO",
                    buttons=((("OK", "cb:1"),),),
                    redact_record=True,
                    on_sent=append_item("a1"),
                ),
                WatchAlert(text="<b>Aviso 2</b>", on_sent=append_item("a2")),
                WatchAlert(text="**Aviso 3**", fmt="markdown", on_sent=append_item("a3")),
            ),
        )

    watcher = Watcher(
        id="multi",
        name="Multi",
        record_title="Título historial",
        state_keys=("base", "items"),
        trigger=lambda _s, tz: IntervalTrigger(minutes=5, timezone=tz),
        check=check,
    )
    # Aviso 1 ok, aviso 2 falla, aviso 3 ok
    app.bot.send_message = AsyncMock(side_effect=[None, RuntimeError("fallo red"), None])
    engine = ProactivityEngine(app, settings, watchers=(watcher,))
    sent = await engine.run_watcher(watcher, now=datetime(2026, 11, 21, 12, 0, tzinfo=TZ))

    assert sent == ["<b>Aviso 1</b> SECRETO", "**Aviso 3**"]
    assert await get_state(settings.database_path, "base") == "guardado"
    assert load_json_list(await get_state(settings.database_path, "items")) == ["a1", "a3"]

    first_send = app.bot.send_message.await_args_list[0].kwargs
    assert first_send["parse_mode"] == ParseMode.HTML
    assert first_send["reply_markup"].inline_keyboard[0][0].callback_data == "cb:1"

    records = [
        c.args for c in app.bot_data["orchestrator"].record_proactive_message.await_args_list
    ]
    assert records == [
        ("123456789", "Título historial", "Aviso 1 [REDACTED]"),
        ("123456789", "Título historial", "**Aviso 3**"),
    ]


@pytest.mark.asyncio
async def test_due_dates_concurrent_mark_done_is_not_overwritten_by_next_alert(
    runner_env, tmp_path
):
    """Pulsar «Hecho» mientras se envía otro vencimiento no pierde el estado DONE."""
    app, settings = runner_env
    vault = tmp_path / "vault"
    (vault / "Alfred").mkdir(parents=True)
    (vault / "Alfred" / "VENCIMIENTOS.md").write_text(
        "- 2026-11-14 | Primer aviso\n- 2026-11-15 | Segundo aviso\n"
    )
    engine = ProactivityEngine(app, settings, long_term_memory=LongTermMemory(vault, "Alfred"))
    first_token: list[str] = []

    async def fake_send(**kwargs):
        data = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        token = data.split(":", 1)[1]
        if not first_token:
            first_token.append(token)
        else:
            # El usuario pulsa «Hecho» en el primer aviso justo mientras sale el segundo
            assert await engine.mark_due_done(first_token[0]) is True

    app.bot.send_message = AsyncMock(side_effect=fake_send)
    sent = await engine.run_watcher(DUE_DATES_WATCHER, now=datetime(2026, 11, 13, 10, 0, tzinfo=TZ))
    assert len(sent) == 2

    saved = load_json_dict(await get_state(settings.database_path, DUE_DATES_STATE_KEY))
    assert saved["2026-11-14|Primer aviso"] == DONE
    assert saved["2026-11-15|Segundo aviso"] == 7


@pytest.mark.asyncio
async def test_watchers_log_only_error_type_on_mcp_failure(runner_env, caplog):
    """Los errores de MCP nunca vuelcan su contenido al log (invariante 4)."""
    app, settings = runner_env
    secret_error = MCPToolError("termo_estado", "http://127.0.0.1:8787 detalle privado secreto")
    app.bot_data["mcp_manager"].has_tool = MagicMock(return_value=True)
    app.bot_data["mcp_manager"].call_json = AsyncMock(side_effect=secret_error)
    engine = ProactivityEngine(app, settings)
    day = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)

    with caplog.at_level(logging.WARNING):
        await engine.run_watcher(TERMO_WATCHER, now=day)
        await engine.run_watcher(TRADEANDO_WATCHER, now=day)

    assert "MCPToolError" in caplog.text
    assert "detalle privado secreto" not in caplog.text


@pytest.mark.asyncio
async def test_start_registers_all_enabled_watchers_from_single_table(runner_env):
    app, settings = runner_env
    settings.termo_skip_shower_keywords = "gimnasio"
    settings.oddspapi_api_key = SecretStr("clave-prueba")
    engine = ProactivityEngine(app, settings)
    await engine.start()

    registered_ids = {job.id for job in engine.scheduler.get_jobs()}
    assert {watcher.id for watcher in WATCHERS} <= registered_ids
    engine.stop()
