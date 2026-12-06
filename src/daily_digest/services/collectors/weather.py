"""Live weather forecast collector powered by Open-Meteo (no API key required)."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"

WMO_WEATHER_CODES: dict[int, tuple[str, str]] = {
    0: ("☀️", "Clear sky"),
    1: ("🌤️", "Mainly clear"),
    2: ("⛅", "Partly cloudy"),
    3: ("☁️", "Overcast"),
    45: ("🌫️", "Fog"),
    48: ("🌫️", "Depositing rime fog"),
    51: ("🌦️", "Light drizzle"),
    53: ("🌦️", "Moderate drizzle"),
    55: ("🌦️", "Dense drizzle"),
    56: ("🌧️", "Light freezing drizzle"),
    57: ("🌧️", "Dense freezing drizzle"),
    61: ("🌧️", "Slight rain"),
    63: ("🌧️", "Moderate rain"),
    65: ("🌧️", "Heavy rain"),
    66: ("🌧️", "Light freezing rain"),
    67: ("🌧️", "Heavy freezing rain"),
    71: ("❄️", "Slight snowfall"),
    73: ("❄️", "Moderate snowfall"),
    75: ("❄️", "Heavy snowfall"),
    77: ("❄️", "Snow grains"),
    80: ("🌦️", "Slight rain showers"),
    81: ("🌧️", "Moderate rain showers"),
    82: ("⛈️", "Violent rain showers"),
    85: ("🌨️", "Slight snow showers"),
    86: ("🌨️", "Heavy snow showers"),
    95: ("⛈️", "Thunderstorm"),
    96: ("⛈️", "Thunderstorm with slight hail"),
    99: ("⛈️", "Thunderstorm with heavy hail"),
}


def weather_code_info(code: int | None) -> tuple[str, str]:
    """Map a WMO weather code to an `(emoji, description)` pair."""
    if code is None:
        return ("🌡️", "Unknown conditions")
    return WMO_WEATHER_CODES.get(int(code), ("🌡️", f"Weather code {code}"))


@dataclass(frozen=True, slots=True)
class WeatherReport:
    """Normalized morning weather report."""

    city: str
    temperature_c: float
    apparent_temp_c: float
    temp_max_c: float
    temp_min_c: float
    precipitation_prob: int | None
    wind_speed_kmh: float | None
    weather_code: int
    emoji: str
    condition: str


@dataclass(frozen=True, slots=True)
class GeocodedCity:
    """Resolved city coordinates from Open-Meteo geocoding."""

    name: str
    country: str
    latitude: float
    longitude: float
    timezone: str | None


async def geocode_city(
    city: str,
    *,
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> GeocodedCity | None:
    """Resolve a city name to coordinates using Open-Meteo geocoding."""
    query = city.strip()
    if not query:
        return None
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        response = await http.get(
            OPEN_METEO_GEOCODE_URL,
            params={"name": query, "count": 1, "language": "en", "format": "json"},
        )
        response.raise_for_status()
        payload = response.json()
        results = payload.get("results") or []
        if not results:
            return None
        first = results[0]
        return GeocodedCity(
            name=str(first["name"]),
            country=str(first.get("country", "")),
            latitude=float(first["latitude"]),
            longitude=float(first["longitude"]),
            timezone=first.get("timezone"),
        )
    finally:
        if owns_client:
            await http.aclose()


async def collect_weather(
    *,
    city: str,
    latitude: float,
    longitude: float,
    timezone: str = "Asia/Kolkata",
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> WeatherReport:
    """Fetch current weather and today's forecast from Open-Meteo."""
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        response = await http.get(
            OPEN_METEO_FORECAST_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
                "daily": (
                    "weather_code,temperature_2m_max,temperature_2m_min,"
                    "precipitation_probability_max"
                ),
                "timezone": timezone,
                "forecast_days": 1,
            },
        )
        response.raise_for_status()
        data = response.json()
    finally:
        if owns_client:
            await http.aclose()

    current = data.get("current") or {}
    daily = data.get("daily") or {}

    def _first(key: str, default: float | int | None = None) -> float | int | None:
        values = daily.get(key)
        if isinstance(values, list) and values:
            return values[0]
        return default

    code_raw = current.get("weather_code", _first("weather_code", 0))
    code = int(code_raw) if code_raw is not None else 0
    emoji, condition = weather_code_info(code)

    temp = float(current["temperature_2m"])
    apparent = float(current.get("apparent_temperature", temp))
    temp_max = float(_first("temperature_2m_max", temp) or temp)
    temp_min = float(_first("temperature_2m_min", temp) or temp)
    precip_raw = _first("precipitation_probability_max", None)
    precip = int(precip_raw) if precip_raw is not None else None
    wind_raw = current.get("wind_speed_10m")
    wind = float(wind_raw) if wind_raw is not None else None

    return WeatherReport(
        city=city,
        temperature_c=temp,
        apparent_temp_c=apparent,
        temp_max_c=temp_max,
        temp_min_c=temp_min,
        precipitation_prob=precip,
        wind_speed_kmh=wind,
        weather_code=code,
        emoji=emoji,
        condition=condition,
    )
