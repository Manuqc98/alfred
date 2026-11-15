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
