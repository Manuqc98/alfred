"""Tests de los datos del briefing preparados en código: previsión del tiempo y precio de la luz."""

import json
from datetime import date

import httpx
import pytest

from alfred.proactivity.briefing_data import (
    OPEN_METEO_URL,
    fetch_forecast,
    format_forecast,
    pvpc_summary,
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


def _pvpc(prices, step_minutes=60, **day):
    items = []
    for index, price in enumerate(prices):
        minutes = index * step_minutes
        items.append(
            {
                "inicio": f"2026-11-13T{minutes // 60:02d}:{minutes % 60:02d}:00+01:00",
                "eur_kwh": price,
            }
        )
    return json.dumps(
        {
            "dias": [
                {"fecha": "2026-11-13", "publicados": True, "precios": items, **day},
                {"fecha": "2026-11-14", "publicados": False},
            ]
        }
    )


def test_pvpc_summary_reports_cheap_and_expensive_hours_with_exact_figures():
    prices = [0.20] * 24
    for hour, price in ((2, 0.10), (3, 0.11), (4, 0.12), (5, 0.13), (14, 0.14), (15, 0.15)):
        prices[hour] = price
    for hour, price in ((19, 0.40), (20, 0.41), (21, 0.39), (9, 0.35)):
        prices[hour] = price

    summary = pvpc_summary(_pvpc(prices, media_eur_kwh=0.2242), TODAY)

    assert summary.splitlines() == [
        "Precio de la luz (PVPC) del 13/11: media 0,224 €/kWh.",
        "Horas más baratas: 2–6 h, 14–16 h (0,100–0,150 €/kWh).",
        "Horas más caras: 9–10 h, 19–22 h (0,350–0,410 €/kWh).",
    ]


def test_pvpc_summary_averages_quarter_hours():
    quarters = [0.20] * 96
    quarters[8:12] = [0.10, 0.10, 0.12, 0.12]  # 02:00–03:00 → media 0,11

    summary = pvpc_summary(_pvpc(quarters, step_minutes=15), TODAY)

    assert "media 0,196 €/kWh" in summary
    assert "0,110–0,200 €/kWh" in summary


def test_pvpc_summary_handles_unpublished_days_and_unexpected_output():
    raw = _pvpc([0.2] * 24)

    assert pvpc_summary(raw, date(2026, 11, 14)) == (
        "Los precios del 14/11 todavía no están publicados."
    )
    # Día ausente, texto de error o JSON con otra forma: se entrega lo que haya, recortado
    assert pvpc_summary(raw, date(2026, 11, 20)) == raw
    assert pvpc_summary("Error: el demonio no responde", TODAY) == "Error: el demonio no responde"
    assert pvpc_summary('{"dias": [{"fecha": "2026-11-13", "precios": []}]}', TODAY).startswith(
        '{"dias"'
    )
    assert len(pvpc_summary("x" * 5000, TODAY)) == 1500
    assert pvpc_summary("", TODAY) == "(sin datos)"
