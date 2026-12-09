"""Synthetic data shaped like the verified QWeather responses."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from yihou_weather.models import Attribution, WeatherBundle, window_dates
from yihou_weather.qweather import _forecasts, _historical_day

ZONE = ZoneInfo("Asia/Shanghai")


def local(day: date, hour: int) -> str:
    return datetime.combine(day, time(hour), ZONE).isoformat(timespec="minutes")


def city_payload() -> dict:
    # All identifiers and coordinates are fabricated for testing.
    city = {"name": "杭州", "adm1": "浙江省", "adm2": "杭州", "country": "中国",
            "type": "city", "tz": ZONE.key, "id": "999000001", "lat": "12.34567", "lon": "123.45678"}
    return {"code": "200", "location": [
        city | {"name": "测试城区", "id": "999000002"},
        city | {"adm1": "测试省", "id": "999000003"},
        city,
    ]}


def history_payload(day: date) -> dict:
    hours = []
    for hour in range(24):
        cloudy = hour < 8
        hours.append({
            "time": local(day, hour), "temp": "12", "text": "多云" if cloudy else "晴",
            "icon": "101" if cloudy else "100", "humidity": "55",
            "precip": "0", "pressure": "1015", "windSpeed": str(hour + 1),
            "windScale": "2", "windDir": "北风", "wind360": "0",
        })
    return {
        "code": "200", "weatherDaily": {"date": day.isoformat(), "tempMax": "19", "tempMin": "7", "precip": "0"},
        "weatherHourly": hours, "refer": {"sources": ["QWeather"], "license": ["Synthetic license"]},
    }


def forecast_payload(anchor: date) -> dict:
    days = []
    for offset in range(4):
        day = anchor + timedelta(days=offset)
        tomorrow = day + timedelta(days=1)
        daytime = {
            "forecastStartTime": local(day, 7), "forecastEndTime": local(day, 19),
            "condition": {"text": "多云", "code": "101"},
            "precipitation": {"amount": {"value": 0, "unit": "mm"}, "probability": 0.5},
            "wind": {"speed": {"value": 1.25, "unit": "m/s"}, "scale": 1,
                     "direction": {"compass": "n", "degree": 0}},
            "windGustMax": {"value": 4.75, "unit": "m/s"},
        }
        nighttime = daytime | {
            "forecastStartTime": local(day, 19), "forecastEndTime": local(tomorrow, 7),
            "condition": {"text": "晴", "code": "100"},
            "precipitation": {"amount": {"value": 0, "unit": "mm"}, "probability": 0},
            "wind": {"speed": {"value": 0, "unit": "m/s"}, "scale": 0,
                     "direction": {"compass": "vrb"}},
        }
        nighttime.pop("windGustMax")
        days.append({
            "forecastStartTime": local(day, 0), "forecastEndTime": local(tomorrow, 0),
            "temperatureMax": {"value": 21.125 + offset, "unit": "°C"},
            "temperatureMin": {"value": 9.375 + offset, "unit": "°C"},
            "daytime": daytime, "nighttime": nighttime,
        })
    return {"metadata": {"tag": "synthetic-tag", "attributions": ["https://example.invalid/weather"]}, "days": days}


def synthetic_bundle(now: datetime) -> WeatherBundle:
    anchor = now.astimezone(ZONE).date()
    dates = window_dates(anchor)
    history = tuple(_historical_day(history_payload(day), day, now, ZONE) for day in dates[:2])
    forecast, attributions, tag = _forecasts(forecast_payload(anchor), dates[2:], now, ZONE)
    return WeatherBundle("杭州", ZONE.key, anchor, now, history + forecast,
                         Attribution(("QWeather",), ("Synthetic license",), attributions, tag))
