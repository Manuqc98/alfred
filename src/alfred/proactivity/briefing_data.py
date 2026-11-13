"""Datos del Morning Briefing que se preparan en código: previsión del tiempo y precio de la luz.

El tiempo sale de Open-Meteo (gratuito, sin clave ni cuenta). Los precios llegan de
`pvpc_precios` (wiz-termo-pvpc) y aquí se resumen: las horas baratas y caras se calculan en
código para que las cifras sean exactas y el prompt no cargue con las 24 horas.
"""

import json
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_TIMEOUT_SECONDS = 10
# Probabilidad de lluvia a partir de la cual una hora cuenta como «lluvia probable»
RAIN_PROBABILITY_THRESHOLD = 50
CHEAP_HOURS = 6
EXPENSIVE_HOURS = 4
PVPC_FALLBACK_CHARS = 1500

_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")

# Códigos de tiempo de la OMM que devuelve Open-Meteo (`weather_code`)
_WMO_DESCRIPTIONS: Dict[int, str] = {
    0: "despejado",
    1: "poco nuboso",
    2: "intervalos nubosos",
    3: "cubierto",
    45: "niebla",
    48: "niebla con cencellada",
    51: "llovizna débil",
    53: "llovizna",
    55: "llovizna intensa",
    56: "llovizna helada",
    57: "llovizna helada intensa",
    61: "lluvia débil",
    63: "lluvia",
    65: "lluvia fuerte",
    66: "lluvia helada",
    67: "lluvia helada fuerte",
    71: "nevada débil",
    73: "nevada",
    75: "nevada fuerte",
    77: "granos de nieve",
    80: "chubascos débiles",
    81: "chubascos",
    82: "chubascos fuertes",
    85: "chubascos de nieve",
    86: "chubascos de nieve fuertes",
    95: "tormenta",
    96: "tormenta con granizo",
    99: "tormenta con granizo fuerte",
}


async def fetch_forecast(
    latitude: float,
    longitude: float,
    timezone: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Previsión de hoy y mañana en Open-Meteo. Las coordenadas van redondeadas a 2 decimales (~1 km)."""
    params: Dict[str, Any] = {
        "latitude": round(latitude, 2),
        "longitude": round(longitude, 2),
        "timezone": timezone,
        "forecast_days": 2,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,precipitation_sum,wind_speed_10m_max"
        ),
        "hourly": "precipitation_probability",
    }
    async with httpx.AsyncClient(timeout=FORECAST_TIMEOUT_SECONDS, transport=transport) as client:
        response = await client.get(OPEN_METEO_URL, params=params)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict) or "daily" not in data:
        raise ValueError("respuesta inesperada de Open-Meteo")
    return data


def _hour_ranges(hours: Sequence[int]) -> str:
    """[14, 15, 16, 20] → «14–17 h, 20–21 h» (cada hora cubre hasta la siguiente)."""
    ranges: List[Tuple[int, int]] = []
    for hour in sorted(set(hours)):
        if ranges and ranges[-1][1] == hour:
            ranges[-1] = (ranges[-1][0], hour + 1)
        else:
            ranges.append((hour, hour + 1))
    return ", ".join(f"{start}–{end} h" for start, end in ranges)


def _at(values: Any, index: int) -> Any:
    return values[index] if isinstance(values, list) and index < len(values) else None


def _number(value: float, decimals: int = 0) -> str:
    return f"{value:.{decimals}f}".replace(".", ",")


def format_forecast(data: Dict[str, Any], today: date) -> str:
    """Texto compacto de la previsión: una línea por día, con las horas de lluvia probable."""
    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}
    rain_hours: Dict[str, List[int]] = {}
    for moment, probability in zip(
        hourly.get("time") or [], hourly.get("precipitation_probability") or []
    ):
        if probability is not None and probability >= RAIN_PROBABILITY_THRESHOLD:
            rain_hours.setdefault(str(moment)[:10], []).append(int(str(moment)[11:13]))

    lines: List[str] = []
    for index, iso_day in enumerate(daily.get("time") or []):
        day = date.fromisoformat(iso_day)
        offset = (day - today).days
        label = {0: "Hoy", 1: "Mañana"}.get(offset, f"{day:%d/%m}")
        parts: List[str] = []
        code = _at(daily.get("weather_code"), index)
        if code is not None:
            parts.append(_WMO_DESCRIPTIONS.get(int(code), f"código de tiempo {code}"))
        low = _at(daily.get("temperature_2m_min"), index)
        high = _at(daily.get("temperature_2m_max"), index)
        if low is not None and high is not None:
            parts.append(f"de {_number(low)} a {_number(high)} °C")
        probability = _at(daily.get("precipitation_probability_max"), index)
        if probability is not None:
            rain = f"probabilidad de lluvia {_number(probability)} %"
            amount = _at(daily.get("precipitation_sum"), index)
            if amount:
                rain += f" ({_number(amount, 1)} mm)"
            parts.append(rain)
        wind = _at(daily.get("wind_speed_10m_max"), index)
        if wind is not None:
            parts.append(f"viento hasta {_number(wind)} km/h")
        line = f"{label} ({_WEEKDAYS[day.weekday()]} {day:%d/%m}): " + ", ".join(parts) + "."
        if rain_hours.get(iso_day):
            line += f" Lluvia probable: {_hour_ranges(rain_hours[iso_day])}."
        lines.append(line)
    return "\n".join(lines) or "(sin previsión)"


def _hourly_prices(day: Dict[str, Any]) -> Dict[int, float]:
    """Precio medio de cada hora (los tramos pueden llegar por horas o por cuartos de hora)."""
    buckets: Dict[int, List[float]] = {}
    for item in day.get("precios") or []:
        hour = datetime.fromisoformat(str(item["inicio"])).hour
        buckets.setdefault(hour, []).append(float(item["eur_kwh"]))
    return {hour: sum(values) / len(values) for hour, values in buckets.items()}


def _price_block(prices: Dict[int, float], hours: Sequence[int]) -> str:
    values = [prices[hour] for hour in hours]
    low, high = _number(min(values), 3), _number(max(values), 3)
    span = low if low == high else f"{low}–{high}"
    return f"{_hour_ranges(hours)} ({span} €/kWh)"


def pvpc_summary(raw: str, day: date) -> str:
    """Resumen del precio de la luz de `day`: media y tramos más baratos y más caros.

    Si la salida de `pvpc_precios` no tiene la forma esperada, se devuelve tal cual (recortada)
    para que el modelo se quede con lo que pueda.
    """
    try:
        data = json.loads(raw)
        entry = next(d for d in data["dias"] if d.get("fecha") == day.isoformat())
        if not entry.get("publicados", True):
            return f"Los precios del {day:%d/%m} todavía no están publicados."
        prices = _hourly_prices(entry)
        if not prices:
            raise ValueError("sin precios")
    except (StopIteration, KeyError, TypeError, ValueError):
        return (raw or "").strip()[:PVPC_FALLBACK_CHARS] or "(sin datos)"

    ranked = sorted(prices, key=lambda hour: prices[hour])
    mean = entry.get("media_eur_kwh") or sum(prices.values()) / len(prices)
    cheap = sorted(ranked[:CHEAP_HOURS])
    expensive = sorted(ranked[-EXPENSIVE_HOURS:])
    return (
        f"Precio de la luz (PVPC) del {day:%d/%m}: media {_number(float(mean), 3)} €/kWh.\n"
        f"Horas más baratas: {_price_block(prices, cheap)}.\n"
        f"Horas más caras: {_price_block(prices, expensive)}."
    )
