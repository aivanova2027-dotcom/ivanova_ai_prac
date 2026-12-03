
from numbers import Real

import requests

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


class WeatherError(Exception):
    """Помилка отримання погоди, зрозуміла веб-рівню.

    Виняток містить статус, який веб-рівень може безпечно повернути клієнту.
    """

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


TIMEOUT_SECONDS = 10


def _request_json(url: str, params: dict[str, str | int | float]) -> dict:
    """Виконати запит до Open-Meteo і повернути перевірений JSON-об'єкт."""
    try:
        response = requests.get(url, params=params, timeout=TIMEOUT_SECONDS)
    except requests.exceptions.Timeout as exc:
        raise WeatherError("Сервіс погоди не відповів вчасно.", 503) from exc
    except requests.exceptions.RequestException as exc:
        raise WeatherError("Сервіс погоди недоступний.", 503) from exc

    if 400 <= response.status_code < 500:
        raise WeatherError("Сервіс відхилив запит до сервісу погоди.", 502)
    if response.status_code >= 500:
        raise WeatherError("Сервіс погоди тимчасово недоступний.", 503)

    try:
        data = response.json()
    except (ValueError, requests.exceptions.JSONDecodeError) as exc:
        raise WeatherError("Сервіс повернув некоректну відповідь.", 502) from exc
    if not isinstance(data, dict):
        raise WeatherError("Сервіс повернув відповідь неочікуваного формату.", 502)
    return data


def find_city(name: str) -> dict[str, str | float]:
    """Знайти координати міста за його назвою.

    Повертається перший результат геокодування з назвою, країною та
    координатами.
    """
    city_name = name.strip()
    if not city_name:
        raise WeatherError("Вкажіть назву міста.", 400)

    data = _request_json(
        GEOCODING_URL,
        {"name": city_name, "count": 1, "language": "uk", "format": "json"},
    )
    results = data.get("results")
    if not isinstance(results, list) or not results:
        raise WeatherError(f"Місто «{city_name}» не знайдено.", 404)

    result = results[0]
    if not isinstance(result, dict):
        raise WeatherError("Сервіс геокодування повернув неочікувану відповідь.", 502)
    city = result.get("name")
    latitude = result.get("latitude")
    longitude = result.get("longitude")
    if (
        not isinstance(city, str)
        or not isinstance(latitude, Real)
        or not isinstance(longitude, Real)
    ):
        raise WeatherError("Сервіс геокодування не повернув координати міста.", 502)

    return {
        "name": city,
        "country": str(result.get("country", "")),
        "latitude": float(latitude),
        "longitude": float(longitude),
    }


def get_current_weather(city: str) -> dict[str, str | float]:
    """Повернути поточну погоду в місті: температуру й швидкість вітру.

    Це функція, яку викликає веб-рівень. Вона поєднує геокодування і запит
    прогнозу та віддає результат у зручному для застосунку вигляді.
    """
    location = find_city(city)
    data = _request_json(
        FORECAST_URL,
        {
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "current": "temperature_2m,wind_speed_10m",
        },
    )

    current = data.get("current")
    units = data.get("current_units", {})
    if not isinstance(current, dict) or not isinstance(units, dict):
        raise WeatherError("Сервіс погоди повернув неповні дані.", 502)

    temperature = current.get("temperature_2m")
    wind_speed = current.get("wind_speed_10m")
    if not isinstance(temperature, Real) or not isinstance(wind_speed, Real):
        raise WeatherError("Сервіс погоди не повернув потрібні значення.", 502)

    return {
        "city": str(location["name"]),
        "country": str(location["country"]),
        "temperature": float(temperature),
        "temperature_unit": str(units.get("temperature_2m", "°C")),
        "wind_speed": float(wind_speed),
        "wind_speed_unit": str(units.get("wind_speed_10m", "km/h")),
    }
