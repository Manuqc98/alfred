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
from alfred.proactivity.engine import ProactivityEngine, _build_keyboard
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
    FOLIO_CONSENTS_STATE_KEY,
    FOLIO_CONSENTS_WATCHER,
    ING_MANUAL_EXTRACTS_WATCHER,
    ING_MONTHLY_STATE_KEY,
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
    _check_folio_consents,
    _check_ing_monthly_extracts,
    _parse_valid_until,
    build_sm1_outcome,
    evaluate_due_dates,
    evaluate_folio_consents,
    evaluate_ing_monthly_extracts,
    evaluate_pc_watch,
    evaluate_termo_down,
    evaluate_termo_status,
    evaluate_tradeando_health,
    first_sunday_of_month,
    target_ing_sunday,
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
    settings.github_token = SecretStr("token-prueba")
    settings.deadman_ping_url = SecretStr("https://hc.example.com/ping/abc")
    settings.stocks200wma_db_path = "/tmp/estado-200wma.sqlite3"
    settings.sm1_close_enabled = True
    settings.sm1_bot_dir = "/tmp/bot-sm1"
    engine = ProactivityEngine(app, settings)
    await engine.start()

    registered_ids = {job.id for job in engine.scheduler.get_jobs()}
    assert {watcher.id for watcher in WATCHERS} <= registered_ids
    engine.stop()


# ----------------------------------------------------------------------
# 8. Consentimientos bancarios de Folio (ADR-028)
# ----------------------------------------------------------------------

FOLIO_NOW = datetime(2026, 12, 6, 9, 30, tzinfo=TZ)
CALENDAR_WRITES = ("gcal_create_event", "gcal_update_event")


class FakeFolioMcp:
    """MCPManager mínimo: Folio (`ledger_consents`) y un Google Calendar en memoria."""

    def __init__(self, consents=None, *, folio_up=True, connect_ok=True, events=None):
        self.consents = list(consents or [])
        self.folio_up = folio_up
        self.connect_ok = connect_ok
        self.events = {e["id"]: dict(e) for e in (events or [])}
        self.calls: list = []
        self._next = 0

    def has_tool(self, name):
        if name == "ledger_consents":
            return self.folio_up
        return name.startswith("gcal_")

    async def connect_server(self, name):
        self.calls.append(("connect_server", name))
        if isinstance(self.connect_ok, Exception):
            raise self.connect_ok
        if self.connect_ok:
            self.folio_up = True
        return self.connect_ok

    async def call_json(self, name, arguments=None):
        args = dict(arguments or {})
        self.calls.append((name, args))
        if name == "ledger_consents":
            return {"consents": self.consents, "truncated": False}
        if name == "gcal_list_events":
            return {"events": list(self.events.values())}
        if name == "gcal_create_event":
            self._next += 1
            event = {"id": f"ev{self._next}", **args}
            self.events[event["id"]] = event
            return {"status": "success", "event": event}
        if name == "gcal_update_event":
            if args["event_id"] not in self.events:
                raise MCPToolError(name, "Not Found")
            self.events[args["event_id"]].update(args)
            return {"status": "success", "event": self.events[args["event_id"]]}
        raise AssertionError(name)

    def count(self, name):
        return sum(1 for call in self.calls if call[0] == name)


def _folio_ctx(mcp, lead_days=7):
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=1,
        folio_consent_lead_days=lead_days,
    )
    return WatchContext(settings=settings, tz=TZ, mcp_manager=mcp)


def _commit_all(state, outcome):
    """Simula el motor: estado base y, por cada aviso entregado, su `on_sent`."""
    state = dict(state)
    state.update(outcome.state_updates)
    for alert in outcome.alerts:
        state.update(alert.commit_updates(state))
    return state


def _reminders(state):
    return load_json_dict(state.get(FOLIO_CONSENTS_STATE_KEY))


def _active(provider, valid_until):
    return {"provider": provider, "status": "active", "validUntil": valid_until}


@pytest.mark.asyncio
async def test_folio_consents_twice_creates_a_single_all_day_event():
    mcp = FakeFolioMcp([_active("ing", "2027-03-01T00:00:00+00:00")])
    ctx = _folio_ctx(mcp)

    first = await _check_folio_consents(ctx, {}, FOLIO_NOW)
    state = _commit_all({}, first)
    second = await _check_folio_consents(ctx, state, FOLIO_NOW)
    state = _commit_all(state, second)

    assert mcp.count("gcal_create_event") == 1
    created = next(args for name, args in mcp.calls if name == "gcal_create_event")
    assert created["summary"] == "🔐 Renovar consentimiento ING (Folio)"
    assert created["start_time"] == "2027-02-22"
    assert created["end_time"] == "2027-02-23"
    assert "folio-consent:ing:2027-03-01" in created["description"]
    assert first.alerts == () and second.alerts == ()
    assert _reminders(state)["ing"] == {"valid_until": "2027-03-01", "event_id": "ev1"}
    assert mcp.count("gcal_delete_event") == 0


def test_evaluate_folio_consents_is_idempotent_with_known_event():
    state = {"ing": {"valid_until": "2027-03-01", "event_id": "ev1"}}
    plan = evaluate_folio_consents([_active("ing", "2027-03-01")], state, FOLIO_NOW, 7, TZ)
    assert plan.actions == () and plan.alerts == ()


@pytest.mark.asyncio
async def test_folio_consents_renewed_moves_existing_event_instead_of_creating():
    mcp = FakeFolioMcp(
        [_active("ing", "2027-06-01")],
        events=[{"id": "ev9", "description": "folio-consent:ing:2027-03-01"}],
    )
    state = {
        FOLIO_CONSENTS_STATE_KEY: dump_json(
            {"ing": {"valid_until": "2027-03-01", "event_id": "ev9"}}
        )
    }

    outcome = await _check_folio_consents(_folio_ctx(mcp), state, FOLIO_NOW)

    assert mcp.count("gcal_create_event") == 0
    update = next(args for name, args in mcp.calls if name == "gcal_update_event")
    assert update["event_id"] == "ev9"
    assert update["start_time"] == "2027-05-25"
    assert "folio-consent:ing:2027-06-01" in update["description"]
    assert _reminders(_commit_all(state, outcome))["ing"]["valid_until"] == "2027-06-01"


@pytest.mark.asyncio
async def test_folio_consents_deleted_event_falls_back_to_create_on_update():
    mcp = FakeFolioMcp([_active("ing", "2027-06-01")])
    state = {
        FOLIO_CONSENTS_STATE_KEY: dump_json(
            {"ing": {"valid_until": "2027-03-01", "event_id": "borrado"}}
        )
    }

    outcome = await _check_folio_consents(_folio_ctx(mcp), state, FOLIO_NOW)

    assert mcp.count("gcal_update_event") == 1
    assert mcp.count("gcal_create_event") == 1
    assert _reminders(_commit_all(state, outcome))["ing"]["event_id"] == "ev1"


@pytest.mark.asyncio
async def test_folio_consents_adopts_existing_marked_event_without_duplicate():
    mcp = FakeFolioMcp(
        [_active("kutxabank", "2027-01-10")],
        events=[
            {"id": "otro", "description": "Cumpleaños"},
            {"id": "previo", "description": "Texto\nfolio-consent:kutxabank:2027-01-10"},
        ],
    )

    outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)

    assert mcp.count("gcal_create_event") == 0
    assert mcp.count("gcal_list_events") == 1
    assert _reminders(_commit_all({}, outcome))["kutxabank"]["event_id"] == "previo"


@pytest.mark.asyncio
async def test_folio_consents_near_expiry_uses_today_and_alerts_once():
    mcp = FakeFolioMcp([_active("trade_republic", "2026-12-09")])
    ctx = _folio_ctx(mcp)

    first = await _check_folio_consents(ctx, {}, FOLIO_NOW)
    state = _commit_all({}, first)
    second = await _check_folio_consents(ctx, state, FOLIO_NOW)

    created = next(args for name, args in mcp.calls if name == "gcal_create_event")
    assert created["start_time"] == "2026-12-06"
    assert created["summary"] == "🔐 Renovar consentimiento Trade Republic (Folio)"
    assert len(first.alerts) == 1
    assert "quedan 3 días" in first.alerts[0].text
    assert "tools/tr-fetch.py login" in first.alerts[0].text
    assert second.alerts == ()
    assert _reminders(state)["trade_republic"]["soon_notified_for"] == "2026-12-09"


def test_folio_consents_soon_alert_not_marked_until_delivered():
    plan = evaluate_folio_consents([_active("ing", "2026-12-10")], {}, FOLIO_NOW, 7, TZ)
    assert len(plan.alerts) == 1
    # Sin entregar, el estado base no lleva la marca: se reintenta en la siguiente revisión
    assert "soon_notified_for" not in plan.state.get("ing", {})


@pytest.mark.asyncio
async def test_folio_consents_needs_reauth_only_alerts_once_until_active_again():
    mcp = FakeFolioMcp(
        [{"provider": "kutxabank", "status": "needs_reauth", "validUntil": "2027-01-10"}]
    )
    ctx = _folio_ctx(mcp)

    first = await _check_folio_consents(ctx, {}, FOLIO_NOW)
    state = _commit_all({}, first)
    repeated = await _check_folio_consents(ctx, state, FOLIO_NOW)
    state = _commit_all(state, repeated)

    assert len(first.alerts) == 1
    assert "Kutxabank" in first.alerts[0].text
    assert "reautorización" in first.alerts[0].text
    # El botón de renovar llega como una fila de botones: así el teclado se construye sin fallar
    keyboard = _build_keyboard(first.alerts[0].buttons).inline_keyboard
    assert [[b.callback_data for b in row] for row in keyboard] == [["fin_reauth:kutxabank"]]
    assert repeated.alerts == ()
    assert all(mcp.count(name) == 0 for name in CALENDAR_WRITES + ("gcal_list_events",))

    # Vuelve a active (y sin caducidad próxima): se limpia la marca
    mcp.consents = [_active("kutxabank", "2027-06-01")]
    state = _commit_all(state, await _check_folio_consents(ctx, state, FOLIO_NOW))
    assert _reminders(state)["kutxabank"]["reauth_notified"] is False

    mcp.consents = [{"provider": "kutxabank", "status": "expired", "validUntil": None}]
    again = await _check_folio_consents(ctx, state, FOLIO_NOW)
    assert len(again.alerts) == 1
    assert "ha caducado" in again.alerts[0].text


@pytest.mark.parametrize("status", ["", "pending", "revoked", None])
def test_folio_consents_ignores_unknown_status(status):
    state = {"kutxabank": {"reauth_notified": True}}
    plan = evaluate_folio_consents(
        [{"provider": "kutxabank", "status": status, "validUntil": "2027-01-10"}],
        state,
        FOLIO_NOW,
        7,
        TZ,
    )
    assert plan.actions == () and plan.alerts == ()
    assert plan.state["kutxabank"]["reauth_notified"] is True

    fresh = evaluate_folio_consents(
        [{"provider": "kutxabank", "status": status}], {}, FOLIO_NOW, 7, TZ
    )
    assert fresh.alerts == ()


def test_folio_consents_ignores_active_without_valid_until_and_clears_reauth():
    state = {"ibkr": {"reauth_notified": True}}
    plan = evaluate_folio_consents(
        [{"provider": "ibkr", "status": "active", "validUntil": None}], state, FOLIO_NOW, 7, TZ
    )
    assert plan.actions == () and plan.alerts == ()
    assert plan.state["ibkr"]["reauth_notified"] is False


def _synced(provider, last_synced, **extra):
    return {"provider": provider, "status": "active", "lastSyncedAt": last_synced, **extra}


@pytest.mark.asyncio
async def test_folio_stale_provider_alerts_once_per_outage():
    mcp = FakeFolioMcp([_synced("ibkr", "2026-12-03T06:00:00+00:00", validUntil=None)])
    ctx = _folio_ctx(mcp)

    first = await _check_folio_consents(ctx, {}, FOLIO_NOW)
    state = _commit_all({}, first)
    repeated = await _check_folio_consents(ctx, state, FOLIO_NOW + timedelta(days=1))

    assert len(first.alerts) == 1
    assert "no sincroniza desde el 03/12/2026" in first.alerts[0].text
    assert repeated.alerts == ()
    assert all(mcp.count(name) == 0 for name in CALENDAR_WRITES)

    # Vuelve a sincronizar y se atasca de nuevo: es otro parón y se avisa otra vez
    mcp.consents = [_synced("ibkr", "2026-12-07T06:00:00+00:00")]
    recovered = await _check_folio_consents(ctx, state, FOLIO_NOW + timedelta(days=1))
    assert recovered.alerts == ()
    again = await _check_folio_consents(ctx, state, FOLIO_NOW + timedelta(days=4))
    assert len(again.alerts) == 1


@pytest.mark.parametrize(
    "last_synced",
    [
        "2026-12-05T06:00:00Z",  # Falló solo hoy: Folio aún lo está reintentando
        None,
        "",
        "ayer",
        "2026-12-01T06:00:00",
        20261201,
    ],
)
def test_folio_stale_ignores_single_failure_and_missing_or_invalid_dates(last_synced):
    plan = evaluate_folio_consents([_synced("ibkr", last_synced)], {}, FOLIO_NOW, 7, TZ)
    assert plan.alerts == ()


def test_folio_stale_not_marked_until_delivered():
    plan = evaluate_folio_consents([_synced("ibkr", "2026-12-03T06:00:00Z")], {}, FOLIO_NOW, 7, TZ)
    assert len(plan.alerts) == 1
    assert "stale_notified_for" not in plan.state.get("ibkr", {})


def test_folio_ibkr_needs_reauth_explains_how_to_renew_the_token():
    consents = [{"provider": "ibkr", "status": "needs_reauth", "validUntil": None}]
    plan = evaluate_folio_consents(consents, {}, FOLIO_NOW, 7, TZ)
    assert len(plan.alerts) == 1
    assert "Folio__Ibkr__Token" in plan.alerts[0].text
    assert "auth-url" not in plan.alerts[0].text


def test_folio_needs_reauth_does_not_add_stale_alert():
    consents = [
        {"provider": "ing", "status": "needs_reauth", "lastSyncedAt": "2026-11-01T06:00:00Z"}
    ]
    plan = evaluate_folio_consents(consents, {}, FOLIO_NOW, 7, TZ)
    assert len(plan.alerts) == 1
    assert "reautorización" in plan.alerts[0].text
    assert "/api/v1/sync/banks/auth-url" in plan.alerts[0].text


@pytest.mark.asyncio
async def test_folio_consents_reconnects_folio_when_started_later():
    mcp = FakeFolioMcp([_active("ing", "2027-03-01")], folio_up=False, connect_ok=True)
    await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)
    assert ("connect_server", "folio") in mcp.calls
    assert mcp.count("ledger_consents") == 1


@pytest.mark.parametrize("connect_ok", [False, OSError("Connection refused")])
@pytest.mark.asyncio
async def test_folio_down_returns_empty_outcome_without_raising(connect_ok):
    mcp = FakeFolioMcp([_active("ing", "2027-03-01")], folio_up=False, connect_ok=connect_ok)
    outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)
    assert outcome == WatchOutcome()
    assert mcp.count("ledger_consents") == 0
    assert all(mcp.count(name) == 0 for name in CALENDAR_WRITES)


@pytest.mark.asyncio
async def test_folio_calendar_failure_keeps_state_for_retry():
    mcp = FakeFolioMcp([_active("ing", "2027-03-01")])

    async def broken_calendar(name, arguments=None):
        if name.startswith("gcal_"):
            raise MCPToolError(name, "Google Calendar no está autenticado")
        return {"consents": mcp.consents}

    mcp.call_json = broken_calendar  # type: ignore[method-assign]
    outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)
    assert _reminders(_commit_all({}, outcome)).get("ing", {}).get("event_id") is None


@pytest.mark.asyncio
async def test_folio_consents_disabled_with_zero_lead_days():
    settings = Settings(
        telegram_bot_token="fake:token", telegram_allowed_user_id=1, folio_consent_lead_days=0
    )
    assert FOLIO_CONSENTS_WATCHER.trigger(settings, TZ) is None
    mcp = FakeFolioMcp([_active("ing", "2026-12-08")])
    outcome = await _check_folio_consents(_folio_ctx(mcp, lead_days=0), {}, FOLIO_NOW)
    assert outcome == WatchOutcome()
    assert mcp.calls == []


def test_folio_watcher_requires_only_calendar_tools_and_runs_at_0930():
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=1)
    assert settings.folio_consent_lead_days == 7
    assert FOLIO_CONSENTS_WATCHER.required_mcp_tools == frozenset(
        {"gcal_list_events", "gcal_create_event", "gcal_update_event"}
    )
    trigger = FOLIO_CONSENTS_WATCHER.trigger(settings, TZ)
    fire = trigger.get_next_fire_time(None, datetime(2026, 12, 6, 8, 0, tzinfo=TZ))
    assert (fire.hour, fire.minute) == (9, 30)
    assert FOLIO_CONSENTS_WATCHER in WATCHERS


@pytest.mark.parametrize(
    "side_effect",
    [
        MCPToolError("ledger_consents", "detalle privado token-ficticio"),
        {"consents": "no-es-lista"},
    ],
)
@pytest.mark.asyncio
async def test_folio_consents_runtime_error_returns_empty_without_leaking_details(
    side_effect, caplog
):
    mcp = FakeFolioMcp()

    async def failing_call(name, arguments=None):
        if isinstance(side_effect, Exception):
            raise side_effect
        return side_effect

    mcp.call_json = failing_call  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger="alfred.proactivity.watchers"):
        outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)

    assert outcome == WatchOutcome()
    assert "detalle privado" not in caplog.text
    assert "token-ficticio" not in caplog.text
    assert all(mcp.count(name) == 0 for name in CALENDAR_WRITES)


def test_folio_consents_ignore_malformed_provider():
    consents = [
        _active("ing\nfake", "2027-03-01"),
        _active("a:b", "2027-03-01"),
        _active("ING", "2027-03-01"),
        _active("x" * 33, "2027-03-01"),
        {"provider": "kutxabank", "status": "expired"},
    ]
    plan = evaluate_folio_consents(consents, {}, FOLIO_NOW, 7, TZ)
    assert plan.actions == ()
    assert len(plan.alerts) == 1 and "Kutxabank" in plan.alerts[0].text


@pytest.mark.parametrize("lead_days", [0, 7, 90])
def test_folio_consents_ignore_extreme_dates_without_overflow(lead_days):
    consents = [_active("ing", "0001-01-01"), _active("ibkr", "9999-12-31")]
    plan = evaluate_folio_consents(consents, {}, FOLIO_NOW, lead_days, TZ)
    # Nunca se planifica un evento cuya fecha o fin de día sea irrepresentable
    for action in plan.actions:
        end = date.fromisoformat(action.event_date) + timedelta(days=1)
        assert end > date.fromisoformat(action.event_date)
    providers = {a.provider for a in plan.actions}
    # 0001-01-01 - lead_days desborda; 9999-12-31 + 1 día también si lead_days == 0
    assert ("ing" in providers) == (lead_days == 0)
    assert ("ibkr" in providers) == (lead_days > 0)


@pytest.mark.asyncio
async def test_folio_consents_extreme_dates_do_not_break_watcher():
    mcp = FakeFolioMcp([_active("ing", "0001-01-01"), _active("ibkr", "9999-12-31")])
    outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)
    assert outcome is not None


@pytest.mark.asyncio
async def test_folio_consents_marker_embedded_in_text_is_not_adopted():
    mcp = FakeFolioMcp(
        [_active("kutxabank", "2027-01-10")],
        events=[
            {"id": "ajeno", "description": "ver folio-consent:kutxabank:2027-01-10 aquí"},
            {"id": "sufijo", "description": "folio-consent:kutxabank:2027-01-10-extra"},
        ],
    )

    outcome = await _check_folio_consents(_folio_ctx(mcp), {}, FOLIO_NOW)

    assert mcp.count("gcal_create_event") == 1
    assert _reminders(_commit_all({}, outcome))["kutxabank"]["event_id"] == "ev1"


def test_folio_consent_lead_days_is_bounded():
    from pydantic import ValidationError

    for bad in (-1, 91):
        with pytest.raises(ValidationError):
            Settings(
                telegram_bot_token="fake:token",
                telegram_allowed_user_id=1,
                folio_consent_lead_days=bad,
            )


def test_parse_valid_until_extreme_timestamp_does_not_overflow():
    # 9999-12-31T23:30Z en Europe/Madrid caería en el año 10000
    assert _parse_valid_until("9999-12-31T23:30:00Z", TZ) is None
    assert _parse_valid_until("9999-12-31T23:30:00Z", None) == date(9999, 12, 31)
    assert _parse_valid_until("2027-03-01T23:30:00Z", TZ) == date(2027, 3, 2)


# ----------------------------------------------------------------------
# 9. Extractos mensuales de ING fuera de PSD2 (ADR-029)
# ----------------------------------------------------------------------

ING_NORMAL_DAY = datetime(2026, 12, 7, 18, 0, tzinfo=TZ)  # Lunes, día siguiente al 1.er domingo
ING_FIRST_SUNDAY = datetime(2027, 1, 3, 18, 0, tzinfo=TZ)


@pytest.mark.parametrize(
    "year, month, expected",
    [
        (2026, 11, date(2026, 11, 1)),  # El mes empieza en domingo
        (2026, 6, date(2026, 6, 7)),  # Empieza en lunes: el domingo cae el día 7
        (2026, 8, date(2026, 8, 2)),  # Empieza en sábado
        (2026, 12, date(2026, 12, 6)),
        (2027, 1, date(2027, 1, 3)),  # Cambio de año
    ],
)
def test_first_sunday_of_month(year, month, expected):
    sunday = first_sunday_of_month(year, month)
    assert sunday == expected and sunday.weekday() == 6 and 1 <= sunday.day <= 7


@pytest.mark.parametrize(
    "today, expected",
    [
        (date(2026, 12, 1), date(2026, 12, 6)),
        (date(2026, 12, 6), date(2026, 12, 6)),  # El propio primer domingo cuenta
        (date(2026, 12, 7), date(2027, 1, 3)),  # Pasado: diciembre → enero
        (date(2026, 12, 31), date(2027, 1, 3)),
    ],
)
def test_target_ing_sunday(today, expected):
    assert target_ing_sunday(today) == expected


class FakeCalendarMcp:
    """MCPManager mínimo con un Google Calendar en memoria (sin borrado)."""

    def __init__(self, events=None):
        self.events = {e["id"]: dict(e) for e in (events or [])}
        self.calls: list = []

    def has_tool(self, name):
        return name in ("gcal_list_events", "gcal_create_event")

    async def call_json(self, name, arguments=None):
        args = dict(arguments or {})
        self.calls.append((name, args))
        if name == "gcal_list_events":
            return {"events": list(self.events.values())}
        if name == "gcal_create_event":
            event = {"id": f"ing{len(self.events) + 1}", **args}
            self.events[event["id"]] = event
            return {"status": "success", "event": event}
        raise AssertionError(name)

    def count(self, name):
        return sum(1 for call in self.calls if call[0] == name)


def _ing_ctx(mcp, **overrides):
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=1, **overrides)
    return WatchContext(settings=settings, tz=TZ, mcp_manager=mcp)


def _ing_state(state):
    return load_json_dict(state.get(ING_MONTHLY_STATE_KEY))


@pytest.mark.asyncio
async def test_ing_monthly_normal_day_books_next_first_sunday_once():
    mcp = FakeCalendarMcp()
    ctx = _ing_ctx(mcp)

    first = await _check_ing_monthly_extracts(ctx, {}, ING_NORMAL_DAY)
    state = _commit_all({}, first)
    second = await _check_ing_monthly_extracts(ctx, state, ING_NORMAL_DAY)

    assert first.alerts == () and second.alerts == ()
    assert mcp.count("gcal_create_event") == 1 and mcp.count("gcal_list_events") == 1
    created = next(args for name, args in mcp.calls if name == "gcal_create_event")
    assert created["summary"] == "🏦 Cargar extractos mensuales de ING (Folio)"
    assert created["start_time"] == "2027-01-03T18:00:00+01:00"
    assert created["end_time"] == "2027-01-03T18:30:00+01:00"
    lines = created["description"].splitlines()
    assert "folio-ing-monthly:2027-01" in lines
    for account in ("Cuenta Naranja", "Plan de Pensiones", "Préstamo Personal"):
        assert account in created["description"]
    assert "#extracto" in created["description"] and "Folio" in created["description"]
    assert "convert-bank-extracts" not in created["description"]
    assert _ing_state(state)["events"] == {"2027-01": "ing1"}


@pytest.mark.asyncio
async def test_ing_monthly_first_sunday_alerts_once_and_books_next_month():
    mcp = FakeCalendarMcp()
    ctx = _ing_ctx(mcp)
    state = {ING_MONTHLY_STATE_KEY: dump_json({"events": {"2027-01": "ing-prev"}})}

    first = await _check_ing_monthly_extracts(ctx, state, ING_FIRST_SUNDAY)

    assert len(first.alerts) == 1
    text = first.alerts[0].text
    assert "Extractos mensuales de ING" in text
    for account in ("Cuenta Naranja", "Plan de Pensiones", "Préstamo Personal"):
        assert account in text
    assert "#extracto" in text and "Extractos/" in text and "convert-bank-extracts" not in text
    # Sin entregar, no queda marcado como avisado
    assert "last_notified_month" not in _ing_state({**state, **first.state_updates})
    created = next(args for name, args in mcp.calls if name == "gcal_create_event")
    assert created["start_time"] == "2027-02-07T18:00:00+01:00"

    state = _commit_all(state, first)
    assert _ing_state(state)["last_notified_month"] == "2027-01"
    again = await _check_ing_monthly_extracts(ctx, state, ING_FIRST_SUNDAY.replace(minute=30))
    assert again.alerts == ()
    assert mcp.count("gcal_create_event") == 1


def test_evaluate_ing_monthly_prunes_events_to_twelve_months():
    events = {f"2025-{m:02d}": f"e{m}" for m in range(1, 13)}
    events.update({"2026-12": "dic", "2027-01": "ene"})
    plan = evaluate_ing_monthly_extracts({"events": events}, date(2026, 12, 10), 18, TZ)
    assert plan.action is None  # Enero de 2027 ya está agendado
    assert len(plan.state["events"]) == 12 and "2025-01" not in plan.state["events"]
    assert "2027-01" in plan.state["events"]


@pytest.mark.asyncio
async def test_ing_monthly_adopts_marked_event_but_not_embedded_marker():
    mcp = FakeCalendarMcp(
        events=[
            {"id": "ajeno", "description": "ver folio-ing-monthly:2027-01 aquí"},
            {"id": "sufijo", "description": "folio-ing-monthly:2027-01-extra"},
        ]
    )
    outcome = await _check_ing_monthly_extracts(_ing_ctx(mcp), {}, ING_NORMAL_DAY)
    assert mcp.count("gcal_create_event") == 1
    assert _ing_state(_commit_all({}, outcome))["events"]["2027-01"] == "ing3"

    mcp = FakeCalendarMcp(
        events=[{"id": "mio", "description": "Texto previo\n  folio-ing-monthly:2027-01  "}]
    )
    outcome = await _check_ing_monthly_extracts(_ing_ctx(mcp), {}, ING_NORMAL_DAY)
    assert mcp.count("gcal_create_event") == 0
    assert _ing_state(_commit_all({}, outcome))["events"]["2027-01"] == "mio"


@pytest.mark.asyncio
async def test_ing_monthly_calendar_failure_keeps_state_for_retry():
    mcp = FakeCalendarMcp()

    async def broken(name, arguments=None):
        raise MCPToolError(name, "Google Calendar no está autenticado")

    mcp.call_json = broken  # type: ignore[method-assign]
    outcome = await _check_ing_monthly_extracts(_ing_ctx(mcp), {}, ING_NORMAL_DAY)
    assert _ing_state(_commit_all({}, outcome))["events"] == {}


@pytest.mark.asyncio
async def test_ing_monthly_disabled():
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=1,
        folio_ing_monthly_reminder_enabled=False,
    )
    assert ING_MANUAL_EXTRACTS_WATCHER.trigger(settings, TZ) is None
    mcp = FakeCalendarMcp()
    ctx = _ing_ctx(mcp, folio_ing_monthly_reminder_enabled=False)
    outcome = await _check_ing_monthly_extracts(ctx, {}, ING_FIRST_SUNDAY)
    assert outcome == WatchOutcome() and mcp.calls == []


def test_ing_monthly_watcher_registration_and_trigger():
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=1)
    assert settings.folio_ing_monthly_reminder_enabled is True
    assert settings.folio_ing_monthly_reminder_hour == 18
    assert ING_MANUAL_EXTRACTS_WATCHER.id == "ing_manual_extracts"
    assert ING_MANUAL_EXTRACTS_WATCHER.name == "Extractos mensuales de ING"
    assert ING_MANUAL_EXTRACTS_WATCHER.required_mcp_tools == frozenset(
        {"gcal_list_events", "gcal_create_event"}
    )
    trigger = ING_MANUAL_EXTRACTS_WATCHER.trigger(settings, TZ)
    fire = trigger.get_next_fire_time(None, datetime(2027, 1, 3, 12, 0, tzinfo=TZ))
    assert (fire.date(), fire.hour, fire.minute) == (date(2027, 1, 3), 18, 0)
    assert ING_MANUAL_EXTRACTS_WATCHER in WATCHERS and len(WATCHERS) == 13


def test_ing_monthly_reminder_hour_is_bounded():
    from pydantic import ValidationError

    for bad in (11, 23):
        with pytest.raises(ValidationError):
            Settings(
                telegram_bot_token="fake:token",
                telegram_allowed_user_id=1,
                folio_ing_monthly_reminder_hour=bad,
            )


def test_attachment_buttons_only_archivable_types_and_at_most_three():
    from alfred.proactivity.heartbeat import attachment_buttons

    listing = {
        "attachments": [
            {"part_id": "1", "filename": "a.pdf", "size": 10},
            {"part_id": "2", "filename": "b.exe", "size": 10},
            {"part_id": "3", "filename": "c.JPG", "size": 10},
            {"part_id": "4", "filename": "d.docx", "size": 10},
            {"part_id": "5", "filename": "e.pdf", "size": 10},
            {"part_id": "../6", "filename": "f.pdf", "size": 10},
            {"part_id": "7", "filename": "g.pdf", "size": "10"},
        ]
    }
    rows = attachment_buttons([("aabbccdd11223344", listing)])
    assert [row[0][1] for row in rows] == [
        "gmatt:aabbccdd11223344:1",
        "gmatt:aabbccdd11223344:3",
        "gmatt:aabbccdd11223344:4",
    ]
    assert attachment_buttons([("no-hex!", listing)]) == ()
    assert attachment_buttons([("aabbccdd11223344", None)]) == ()
    assert all(len(row[0][1].encode()) <= 64 for row in rows)
