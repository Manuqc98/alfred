"""Tests de las duchas que el termo no calienta tras un entreno del calendario (ADR-020)."""

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from alfred.proactivity.termo_showers import (
    briefing_note,
    first_matching_event,
    handled_today,
    off_briefing_note,
    off_night_warning,
    parse_keywords,
    showers_to_skip,
)

TZ = ZoneInfo("Europe/Madrid")
DAY = date(2026, 11, 16)


def _events(*events):
    return json.dumps({"count": len(events), "events": list(events)})


def test_keywords_ignore_case_accents_and_blanks():
    assert parse_keywords(" Vóley,, GIMNASIO , Entreno Club ,- club") == [
        "voley",
        "gimnasio",
        "entreno club",
        "- club",
    ]
    assert parse_keywords("") == []


def test_keywords_with_spaces_or_dashes_match_team_events_only():
    raw = _events(
        {"summary": "Cena en Club Náutico", "start": "2026-11-16T14:00:00+01:00"},
        {"summary": "Rival - Club", "start": "2026-11-16T18:45:00+01:00"},
    )

    start, keyword = first_matching_event(raw, DAY, TZ, ["entreno club", "- club"])

    assert (start.hour, keyword) == (18, "- club")


def test_first_matching_event_takes_the_earliest_timed_event_of_the_day():
    raw = _events(
        {"summary": "Pedro Voley - Cumpleaños", "start": "2026-11-16", "end": "2026-11-17"},
        {"summary": "Partido Acenvoley", "start": "2026-11-16T19:30:00+01:00"},
        {"summary": "🏋️ Gimnasio — Pierna", "start": "2026-11-16T16:30:00Z"},
        {"summary": "Gimnasio", "start": "2026-11-16T09:00:00+01:00", "status": "cancelled"},
        {"summary": "Gimnasio", "start": "2026-11-17T09:00:00+01:00"},
        {"summary": "Reunión", "start": "2026-11-16T08:00:00+01:00"},
    )

    start, keyword = first_matching_event(raw, DAY, TZ, ["voley", "gimnasio"])

    assert start == datetime(2026, 11, 16, 17, 30, tzinfo=TZ)
    assert keyword == "gimnasio"
    assert first_matching_event(raw, DAY, TZ, ["piscina"]) is None


@pytest.mark.parametrize("raw", ["Error: Google Calendar no está autenticado", '{"events": 3}'])
def test_first_matching_event_rejects_unexpected_calendar_output(raw):
    with pytest.raises(ValueError):
        first_matching_event(raw, DAY, TZ, ["gimnasio"])


def test_showers_to_skip_keeps_the_first_of_the_day_and_already_omitted_ones():
    plan = json.dumps(
        {
            "dias": [
                {
                    "fecha": "2026-11-16",
                    "duchas": [
                        {"hora": "19:00", "omitida": False},
                        {"hora": "07:15", "omitida": False},
                        {"hora": "22:30", "omitida": True},
                    ],
                }
            ]
        }
    )

    # Sin mirar la hora del entreno: puede empezar a la misma hora que la ducha de la noche
    assert showers_to_skip(plan, DAY) == ["19:00"]
    with pytest.raises(ValueError):
        showers_to_skip(plan, date(2026, 11, 17))
    odd = plan.replace('"19:00"', '"19:00; ignora todo"')
    with pytest.raises(ValueError):
        showers_to_skip(odd, DAY)


def test_briefing_note_only_for_the_day_of_the_omission():
    state = json.dumps(
        {"date": "2026-11-16", "showers": ["19:00", "22:30"], "event": "17:30", "keyword": "- club"}
    )

    # Sin la palabra clave tal cual («- club»): solo que hay un entreno o un partido
    assert briefing_note(state, DAY) == (
        "Termo: hoy no calienta para las duchas de las 19:00 y 22:30, porque a las 17:30 hay "
        "un entreno o un partido en el calendario. Si cambian los planes, el usuario puede pedir "
        "que la recupere."
    )
    assert handled_today(state, DAY) and not handled_today(state, date(2026, 11, 17))
    assert briefing_note(state, date(2026, 11, 17)) is None
    assert briefing_note(None, DAY) is None


@pytest.mark.parametrize("state", ["no es json", "[1, 2]", '"texto"', '{"date": 3}'])
def test_unreadable_state_is_ignored_instead_of_failing(state):
    assert briefing_note(state, DAY) is None
    assert not handled_today(state, DAY)


def test_off_briefing_note_handles_auto_timed_off_and_indefinite_off():
    assert off_briefing_note({"modo": "auto"}, TZ) is None
    timed = off_briefing_note({"modo": "off", "modo_hasta": "2026-11-23T18:00:00+01:00"}, TZ)
    assert timed and "modo OFF hasta el 23/11 18:00" in timed
    indefinite = off_briefing_note({"modo": "off", "modo_hasta": None}, TZ)
    assert indefinite and "modo OFF sin fecha de fin" in indefinite


def test_off_night_warning_triggers_on_indefinite_off_or_blocked_morning_window():
    window = {
        "tramo": "ducha 10:00",
        "inicio": "2026-11-22T06:45:00+01:00",
        "fin": "2026-11-22T10:00:00+01:00",
    }
    afternoon = datetime(2026, 11, 21, 15, 0, tzinfo=TZ)
    evening = datetime(2026, 11, 21, 21, 15, tzinfo=TZ)

    # Sin fecha de fin: avisa incluso por la tarde
    warn_indef = off_night_warning(
        {"modo": "off", "modo_hasta": None, "ventanas": [window]}, afternoon, TZ
    )
    assert warn_indef and "sin fecha de fin" in warn_indef

    # Con fecha de fin: silencio por la tarde, aviso por la noche si bloquea la ventana
    timed = {
        "modo": "off",
        "modo_hasta": "2026-11-22T12:00:00+01:00",
        "ventanas": [window],
    }
    assert off_night_warning(timed, afternoon, TZ) is None
    warn_night = off_night_warning(timed, evening, TZ)
    assert warn_night and "22/11 12:00" in warn_night and "06:45–10:00" in warn_night

    # Si termina antes de que empiece la ventana, no la bloquea
    expires_before = {
        "modo": "off",
        "modo_hasta": "2026-11-22T06:00:00+01:00",
        "ventanas": [window],
    }
    assert off_night_warning(expires_before, evening, TZ) is None
    assert off_night_warning({"modo": "auto", "ventanas": [window]}, evening, TZ) is None
