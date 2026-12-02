"""Tests de los datos del briefing preparados en código: la previsión del tiempo."""

from datetime import date

import httpx
import pytest

from alfred.proactivity.briefing_data import (
    OPEN_METEO_URL,
    fetch_forecast,
    format_forecast,
)

TODAY = date(2026, 11, 13)


def _forecast():
    hours = [f"2026-11-13T{h:02d}:00" for h in range(24)] + [
        f"2026-11-14T{h:02d}:00" for h in range(24)
    ]
    probability = [0] * 48
    for index in (24 + 14, 24 + 15, 24 + 16, 24 + 20):
        probability[index] = 70
    return {
        "hourly": {"time": hours, "precipitation_probability": probability},
        "daily": {
            "time": ["2026-11-13", "2026-11-14"],
            "weather_code": [3, 80],
            "temperature_2m_max": [15.9, 14.0],
            "temperature_2m_min": [11.8, 11.0],
            "precipitation_probability_max": [13, 70],
            "precipitation_sum": [0.0, 1.2],
            "wind_speed_10m_max": [18.4, 16.1],
        },
    }


def test_format_forecast_lists_today_and_tomorrow_with_rain_hours():
    today, tomorrow = format_forecast(_forecast(), TODAY).splitlines()

    assert today == (
        "Hoy (viernes 13/11): cubierto, de 12 a 16 °C, probabilidad de lluvia 13 %, "
        "viento hasta 18 km/h."
    )
    assert tomorrow == (
        "Mañana (sábado 14/11): chubascos débiles, de 11 a 14 °C, probabilidad de lluvia 70 % "
        "(1,2 mm), viento hasta 16 km/h. Lluvia probable: 14–17 h, 20–21 h."
    )


def test_format_forecast_tolerates_missing_fields_and_unknown_codes():
    data = {"daily": {"time": ["2026-11-13"], "weather_code": [123]}}

    assert format_forecast(data, TODAY) == "Hoy (viernes 13/11): código de tiempo 123."
    assert format_forecast({}, TODAY) == "(sin previsión)"


@pytest.mark.asyncio
async def test_fetch_forecast_rounds_coordinates_and_rejects_bad_answers():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_forecast())

    data = await fetch_forecast(
        40.123456, -3.987654, "Europe/Madrid", transport=httpx.MockTransport(handler)
    )

    assert data["daily"]["time"] == ["2026-11-13", "2026-11-14"]
    url = requests[0].url
    assert str(url).startswith(OPEN_METEO_URL)
    assert url.params["latitude"] == "40.12" and url.params["longitude"] == "-3.99"
    assert url.params["timezone"] == "Europe/Madrid" and url.params["forecast_days"] == "2"

    with pytest.raises(httpx.HTTPStatusError):
        await fetch_forecast(
            40.0,
            -3.0,
            "Europe/Madrid",
            transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        )
    with pytest.raises(ValueError):
        await fetch_forecast(
            40.0,
            -3.0,
            "Europe/Madrid",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"error": True})),
        )


def test_parse_llm_json_handles_plain_fenced_and_invalid():
    from alfred.proactivity.briefing_data import parse_llm_json

    assert parse_llm_json('{"enfoque": "Día tranquilo"}') == {"enfoque": "Día tranquilo"}
    assert parse_llm_json('```json\n{"notificar": []}\n```') == {"notificar": []}
    assert parse_llm_json('Aquí tienes:\n{"a": 1}') == {"a": 1}
    assert parse_llm_json("[1, 2, 3]") is None
    assert parse_llm_json("sin json") is None
    assert parse_llm_json(None) is None


def test_email_parsing_validation_and_formatting():
    import json

    from alfred.proactivity.briefing_data import (
        clean_sender,
        format_email_bullets,
        parse_unread_emails,
        validate_email_picks,
    )

    payload = json.dumps(
        {
            "count": 3,
            "messages": [
                {
                    "id": "m1",
                    "thread_id": "t1",
                    "from": '"Banco Demo" <avisos@banco.example>',
                    "subject": "Factura pendiente",
                    "date": "2026-11-22",
                    "snippet": "Vence mañana",
                },
                {
                    "id": "m2",
                    "thread_id": "t1",
                    "from": '"Banco Demo" <avisos@banco.example>',
                    "subject": "Re: Factura pendiente",
                    "date": "2026-11-22",
                    "snippet": "Segundo correo del mismo hilo",
                },
                {
                    "id": "m3",
                    "thread_id": "t3",
                    "from": "promo@tienda.example",
                    "subject": "Descuento 20%",
                    "date": "2026-11-22",
                    "snippet": "Oferta",
                },
            ],
        }
    )
    wrapped = f'<untrusted_external_content source="gmail_list_unread">\n{payload}\n</untrusted_external_content>'
    emails = parse_unread_emails(wrapped)
    assert emails is not None and len(emails) == 3
    assert clean_sender(emails[0].sender) == "Banco Demo"
    assert clean_sender(emails[2].sender) == "promo@tienda.example"

    # ID inventado se descarta y dos mensajes del mismo hilo se deduplican
    picked = validate_email_picks(
        [
            {"id": "inventado_999", "motivo": "Alucinación"},
            {"id": "m1", "motivo": "Confirmar pago antes de las 18:00"},
            {"id": "m2", "motivo": "Duplicado del mismo hilo"},
        ],
        emails,
    )
    assert len(picked) == 1 and picked[0][0].id == "m1"
    rendered = format_email_bullets(picked)
    assert rendered == "- **Banco Demo** — *Factura pendiente*: Confirmar pago antes de las 18:00"
    assert parse_unread_emails("Error consultando Gmail: timeout") is None


def test_day_events_and_today_tasks_filter_strictly():
    from zoneinfo import ZoneInfo

    from alfred.proactivity.briefing_data import format_day_events, format_today_tasks

    tz = ZoneInfo("Europe/Madrid")
    day = date(2026, 11, 22)
    events = [
        {"summary": "Viaje", "start": "2026-11-21", "end": "2026-11-23"},
        {"summary": "Terminó ayer", "start": "2026-11-21", "end": "2026-11-22"},
        {"summary": "Cancelado", "start": "2026-11-22T09:00:00+01:00", "status": "cancelled"},
        {
            "summary": "Partido",
            "start": "2026-11-22T18:00:00+01:00",
            "end": "2026-11-22T20:00:00+01:00",
            "location": "Pabellón",
        },
        {
            "summary": "Café",
            "start": "2026-11-22T10:30:00+01:00",
            "end": "2026-11-22T11:15:00+01:00",
        },
        {"summary": "Mañana", "start": "2026-11-23T09:00:00+01:00"},
    ]
    rendered = format_day_events(events, day, tz)
    lines = rendered.splitlines()
    assert lines == [
        "- Todo el día — **Viaje**",
        "- **10:30–11:15** — Café",
        "- **18:00–20:00** — Partido (Pabellón)",
    ]

    tasks = [
        {"title": "Vencida", "status": "needsAction", "due": "2026-11-20T00:00:00.000Z"},
        {"title": "Hoy", "status": "needsAction", "due": "2026-11-22T00:00:00.000Z"},
        {"title": "Futura", "status": "needsAction", "due": "2026-11-25T00:00:00.000Z"},
        {"title": "Sin fecha", "status": "needsAction", "due": None},
        {"title": "Ya hecha", "status": "completed", "due": "2026-11-22T00:00:00.000Z"},
    ]
    assert format_today_tasks(tasks, day) == [
        "- ⚠️ **Vencida** (vencida el 20/11)",
        "- 📌 **Hoy** (vence hoy)",
    ]


def test_tradeando_and_casa_y_dia_omit_missing_entries():
    import json

    from alfred.proactivity.briefing_data import format_casa_y_dia, format_tradeando_line

    raw_profit = json.dumps({"closed_trades": 2, "pnl_cash_net": 125.5, "events": [{}, {}]})
    assert (
        format_tradeando_line(raw_profit, has_session_today=True)
        == "Tradeando: ayer 2 operaciones cerradas (+125,50 $); hoy hay sesión de mercado salvo festivo en EE. UU."
    )
    raw_empty = json.dumps({"closed_trades": 0, "pnl_cash_net": 0.0, "events": []})
    assert (
        format_tradeando_line(raw_empty, has_session_today=False)
        == "Tradeando: ayer sin operaciones."
    )
    assert format_tradeando_line(None, has_session_today=False) is None

    # Sin aviso de termo (modo auto) nunca aparece línea del termo
    casa = format_casa_y_dia("Hoy (domingo 22/11): despejado.\nMañana: lluvia.", None, None)
    assert casa == "🏠 **Casa y día**\n- 🌤️ Hoy (domingo 22/11): despejado."
    assert "Termo" not in casa
    assert format_casa_y_dia(None, None, None) is None


def test_heartbeat_seen_ids_refreshes_active_and_caps_size():
    from alfred.proactivity.heartbeat import update_seen_ids

    updated = update_seen_ids(["old1", "keep_active", "old2"], ["keep_active", "new1"], max_items=3)
    assert updated == ["old2", "keep_active", "new1"]


def test_hevy_week_deterministic_workouts_and_strict_prs():
    from alfred.proactivity.hevy_week import (
        find_new_records,
        format_new_records,
        format_week_workouts,
    )

    workouts = [
        {
            "workout_date": "2026-11-16",
            "title": "Pierna y Core",
            "duration_minutes": 64.6,
            "total_sets": 18,
            "total_volume_kg": 8420.4,
        }
    ]
    assert format_week_workouts(workouts) == (
        "- **lun 16/11 — Pierna y Core**: 65 min · 18 series · 8.420 kg"
    )

    exercises = [
        {
            "exercise_title": "Bench Press (Barbell)",
            "peso_max_semana": 80.0,
            "mejor_1rm_semana": 93.34,
            "mejor_1rm_antes": 90.0,
        },
        {
            "exercise_title": "Nuevo ejercicio",
            "peso_max_semana": 50.0,
            "mejor_1rm_semana": 60.0,
            "mejor_1rm_antes": None,
        },
        {
            "exercise_title": "Peso corporal",
            "peso_max_semana": 0.0,
            "mejor_1rm_semana": 10.0,
            "mejor_1rm_antes": 0.0,
        },
        {
            "exercise_title": "Empate redondeado",
            "peso_max_semana": 100.0,
            "mejor_1rm_semana": 110.04,
            "mejor_1rm_antes": 110.0,
        },
        {
            "exercise_title": "Por debajo",
            "peso_max_semana": 70.0,
            "mejor_1rm_semana": 85.0,
            "mejor_1rm_antes": 92.5,
        },
    ]
    records = find_new_records(exercises)
    assert len(records) == 1
    assert records[0]["exercise"] == "Bench Press (Barbell)"
    assert records[0]["delta"] == 3.3
    assert (
        format_new_records(exercises)
        == "- **Bench Press (Barbell)**: 1RM est. 93,3 kg (+3,3 kg sobre 90,0 kg; máx. 80 kg)"
    )
    assert format_new_records([]) == "- Sin nuevos récords esta semana."


def test_weekly_review_deduplicates_day_prefix_agenda_error_and_focuses_heading():
    from alfred.proactivity.briefing_data import assemble_weekly_review
    from alfred.proactivity.hevy_week import format_week_workouts

    workouts = [
        {
            "workout_date": "2026-11-23",
            "title": "Lunes 23/11 — Fuerza de pierna",
            "duration_minutes": 60,
            "total_sets": 18,
            "total_volume_kg": 4508,
        },
        {
            "workout_date": "2026-11-24",
            "title": "mar 24/11 — Tren superior",
            "duration_minutes": 40,
            "total_sets": 16,
            "total_volume_kg": 3200,
        },
    ]
    workouts_md = format_week_workouts(workouts)
    assert workouts_md == (
        "- **lun 23/11 — Fuerza de pierna**: 60 min · 18 series · 4.508 kg\n"
        "- **mar 24/11 — Tren superior**: 40 min · 16 series · 3.200 kg"
    )

    err = "- ⚠️ Google Calendar no disponible."
    review = assemble_weekly_review(
        date(2026, 11, 23),
        date(2026, 11, 29),
        workouts_section=workouts_md,
        past_events_section=err,
        next_events_section=err,
        tasks_section="- Sin tareas.",
        inbox_section="- Sin notas.",
        focuses_text=(
            "🎩 **Focos Estratégicos para la Próxima Semana**\n\n"
            "1. Cerrar gestiones pendientes.\n"
            "2. Mantener tres sesiones de fuerza.\n"
            "3. Vaciar el inbox."
        ),
    )
    assert review.count("Google Calendar no disponible") == 1
    assert "**Esta semana:**" not in review
    assert "**Próxima semana:**" not in review
    assert "Focos Estratégicos" not in review
    assert "🎯 **Focos para la próxima semana**\n1. Cerrar gestiones pendientes." in review

    fallback = assemble_weekly_review(
        date(2026, 11, 23),
        date(2026, 11, 29),
        workouts_section=workouts_md,
        past_events_section="- lun 23/11: Reunión",
        next_events_section="- mar 01/12: Dentista",
        tasks_section="- Sin tareas.",
        inbox_section="- Sin notas.",
        focuses_text="⚠️ No he podido generar los focos con IA (cuota agotada).",
    )
    assert "**Esta semana:**" in fallback and "**Próxima semana:**" in fallback
    assert "⚠️ No he podido generar los focos con IA (cuota agotada)." in fallback
