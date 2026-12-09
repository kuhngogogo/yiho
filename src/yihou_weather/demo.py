"""Synthetic fixture for the installed application's offline render command."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .cache import CacheStatus, CachedWeather
from .models import (
    DAY_ROLES, Attribution, Condition, DailyWeather, ForecastDetail, ForecastPeriod,
    HistoryDetail, HistoryHour, WeatherBundle, window_dates,
)


def synthetic_weather(*, now: datetime | None = None) -> CachedWeather:
    zone = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 1, 7, 30, tzinfo=zone) if now is None else now.astimezone(zone)
    dates = window_dates(now.date())
    days = []
    for index, (day, role, (high, low, text)) in enumerate(zip(
        dates, DAY_ROLES, ((18, 8, "多云"), (20, 10, "晴"), (24, 13, "多云"), (21, 16, "小雨"),
                           (17, 9, "阴"), (15, 6, "晴")), strict=True,
    )):
        condition = Condition(text)
        if role == "history":
            hours = tuple(
                HistoryHour(datetime.combine(day, time(hour), zone), condition, 12, None,
                            0, None, 3.6, 1, "1", "北风", 0)
                for hour in range(24)
            )
            history = HistoryDetail(0, hours, condition, ((text, 24),), 1, 1, 24,
                                    ("QWeather",), ("Synthetic fixture",))
            days.append(DailyWeather(day, role, "historical", high, low, condition, now, history_detail=history))
            continue
        midnight = datetime.combine(day, time(0), zone)
        morning, evening = midnight.replace(hour=7), midnight.replace(hour=19)
        tomorrow = midnight + timedelta(days=1)
        next_morning = tomorrow.replace(hour=7)
        rainy, windy = index == 3, index == 4
        daytime = ForecastPeriod(morning, evening, condition, 0.2 if rainy else 0, 0.65 if rainy else 0.1,
                                 7.2 if windy else 1, 11 if windy else 3, 4 if windy else 1, "n", 0)
        nighttime = ForecastPeriod(evening, next_morning, Condition("晴"), 0, 0, 1, None, 1, "n", 0)
        days.append(DailyWeather(day, role, "forecast", high, low, condition, now,
                                 forecast_detail=ForecastDetail(midnight, tomorrow, daytime, nighttime)))
    bundle = WeatherBundle("杭州", zone.key, now.date(), now, tuple(days),
                           Attribution(("QWeather",), ("Synthetic fixture",), ("https://example.invalid/weather",)))
    return CachedWeather(CacheStatus.FRESH, bundle)
