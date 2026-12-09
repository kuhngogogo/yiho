"""Weather records shared by the adapter and future refresh consumers."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import ClassVar, Literal
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 2
DayRole = Literal["history", "today", "future"]
DataKind = Literal["historical", "forecast"]
DAY_ROLES: tuple[DayRole, ...] = ("history", "history", "today", "future", "future", "future")


class WeatherDataError(ValueError):
    """Weather records do not satisfy the expected source or bundle schema."""


def window_dates(anchor: date) -> tuple[date, ...]:
    return tuple(anchor + timedelta(days=offset) for offset in range(-2, 4))


@dataclass(frozen=True, slots=True)
class Condition:
    text: str
    code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise WeatherDataError("Weather condition text is required.")
        if self.code is not None and not isinstance(self.code, str):
            raise WeatherDataError("Weather condition code is invalid.")


def _finite(value, *, minimum=None, maximum=None, optional=False) -> None:
    if value is None and optional:
        return
    if (type(value) not in (int, float) or not math.isfinite(value)
            or minimum is not None and value < minimum or maximum is not None and value > maximum):
        raise WeatherDataError("Invalid numeric weather measurement.")


def exact_temperature(value: object) -> Decimal:
    if type(value) in (int, float, str, Decimal):
        try:
            result = Decimal(str(value))
            if result.is_finite():
                return result
        except InvalidOperation:
            pass
    raise WeatherDataError("Invalid temperature measurement.")


@dataclass(frozen=True, slots=True)
class HistoryHour:
    time: datetime
    condition: Condition
    temp_c: float | None
    humidity_pct: float | None
    precip_mm: float | None
    pressure_hpa: float | None
    wind_speed_kmh: float | None
    wind_speed_ms: float | None
    wind_scale: str | None
    wind_direction: str | None
    wind_degree: int | None
    wind_gust_ms: float | None = None
    precip_probability: float | None = None

    def __post_init__(self) -> None:
        _finite(self.temp_c, optional=True)
        _finite(self.humidity_pct, minimum=0, maximum=100, optional=True)
        for value in (self.precip_mm, self.pressure_hpa, self.wind_speed_ms, self.wind_speed_kmh,
                      self.wind_gust_ms):
            _finite(value, minimum=0, optional=True)
        _finite(self.wind_degree, minimum=0, maximum=360, optional=True)
        _finite(self.precip_probability, minimum=0, maximum=1, optional=True)


@dataclass(frozen=True, slots=True)
class HistoryDetail:
    precip_mm: float
    hours: tuple[HistoryHour, ...]
    representative_condition: Condition
    condition_counts: tuple[tuple[str, int], ...]
    wind_min_ms: float | None
    wind_max_ms: float | None
    wind_sample_count: int
    sources: tuple[str, ...]
    licenses: tuple[str, ...]
    source_wind_unit: str = "km/h"
    precip_probability: float | None = None
    wind_gust_ms: float | None = None

    def __post_init__(self) -> None:
        _finite(self.precip_mm, minimum=0)
        for value in (self.wind_min_ms, self.wind_max_ms, self.wind_gust_ms):
            _finite(value, minimum=0, optional=True)
        _finite(self.precip_probability, minimum=0, maximum=1, optional=True)


@dataclass(frozen=True, slots=True)
class ForecastPeriod:
    start: datetime
    end: datetime
    condition: Condition
    precip_mm: float | None
    precip_probability: float | None
    wind_speed_ms: float | None
    wind_gust_ms: float | None
    wind_scale: int | None
    wind_compass: str | None
    wind_degree: int | None
    precipitation_type: str | None = None

    def __post_init__(self) -> None:
        for value in (self.precip_mm, self.wind_speed_ms, self.wind_gust_ms):
            _finite(value, minimum=0, optional=True)
        _finite(self.precip_probability, minimum=0, maximum=1, optional=True)
        _finite(self.wind_scale, minimum=0, maximum=12, optional=True)
        _finite(self.wind_degree, minimum=0, maximum=359, optional=True)
        if self.precipitation_type is not None and (
            not isinstance(self.precipitation_type, str) or not self.precipitation_type.strip()
        ):
            raise WeatherDataError("Invalid forecast precipitation type.")


@dataclass(frozen=True, slots=True)
class ForecastDetail:
    start: datetime
    end: datetime
    daytime: ForecastPeriod
    nighttime: ForecastPeriod


@dataclass(frozen=True, slots=True)
class DailyWeather:
    date: date
    day_role: DayRole
    data_kind: DataKind
    temp_max_c: float | Decimal | None
    temp_min_c: float | Decimal | None
    condition: Condition
    fetched_at: datetime
    history_detail: HistoryDetail | None = None
    forecast_detail: ForecastDetail | None = None
    _partial_forecast: ClassVar[bool] = False

    def __post_init__(self) -> None:
        allow_missing = self._partial_forecast and self.day_role in ("today", "future")
        for value in (self.temp_max_c, self.temp_min_c):
            if isinstance(value, Decimal):
                exact_temperature(value)
            else:
                _finite(value, optional=allow_missing)
        if (self.temp_max_c is not None and self.temp_min_c is not None
                and self.temp_max_c < self.temp_min_c):
            raise WeatherDataError("Daily temperature bounds are invalid.")
        if self.fetched_at.utcoffset() is None:
            raise WeatherDataError("Weather fetch time must include a timezone.")
        if self.day_role == "history":
            if self.data_kind == "historical" and self.history_detail is not None and self.forecast_detail is None:
                return
        elif self.day_role in ("today", "future"):
            if self.data_kind == "forecast" and self.forecast_detail is not None and self.history_detail is None:
                return
        raise WeatherDataError("Daily role, data kind and detail do not agree.")


class V2ForecastWeather(DailyWeather):
    """An opt-in V2 forecast whose valid period evidence survives missing extrema."""

    __slots__ = ()
    _partial_forecast = True


@dataclass(frozen=True, slots=True)
class Attribution:
    history_sources: tuple[str, ...]
    history_licenses: tuple[str, ...]
    forecast_attributions: tuple[str, ...]
    forecast_tag: str | None = None


@dataclass(frozen=True, slots=True)
class WeatherBundle:
    city: str
    timezone: str
    window_anchor_date: date
    generated_at: datetime
    days: tuple[DailyWeather, ...]
    attribution: Attribution
    schema_version: int = SCHEMA_VERSION
    allow_partial_forecasts: ClassVar[bool] = False

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise WeatherDataError("Unsupported weather bundle schema version.")
        if self.generated_at.utcoffset() is None:
            raise WeatherDataError("Bundle generation time must include a timezone.")
        if self.timezone != "Asia/Shanghai" or not isinstance(self.city, str) or not self.city.strip():
            raise WeatherDataError("Weather bundle location or timezone is invalid.")
        zone = ZoneInfo(self.timezone)
        if self.generated_at.astimezone(zone).date() != self.window_anchor_date:
            raise WeatherDataError("Weather generation date does not match the window anchor.")
        if (tuple(day.date for day in self.days) != window_dates(self.window_anchor_date)
                or tuple(day.day_role for day in self.days) != DAY_ROLES):
            raise WeatherDataError("Weather bundle must have six unique, consecutive days in window order.")
        if not self.attribution.forecast_attributions:
            raise WeatherDataError("Forecast attribution is required.")
        for day in self.days:
            if not self.allow_partial_forecasts and (day.temp_max_c is None or day.temp_min_c is None):
                raise WeatherDataError("This weather bundle requires both temperature bounds.")
            fetched_date = day.fetched_at.astimezone(zone).date()
            retained_history = (self.allow_partial_forecasts and day.day_role == "history"
                                and day.date < fetched_date == self.window_anchor_date - timedelta(days=1))
            if day.fetched_at > self.generated_at or (fetched_date != self.window_anchor_date and not retained_history):
                raise WeatherDataError("Weather fetch timestamp is outside the bundle window.")
            if day.history_detail is not None:
                hours = tuple(hour.time for hour in day.history_detail.hours)
                expected = tuple(datetime.combine(day.date, time(hour), zone) for hour in range(24))
                if hours != expected:
                    raise WeatherDataError("Cached history must cover 24 unique consecutive local hours.")
            else:
                detail = day.forecast_detail
                tomorrow = day.date + timedelta(days=1)
                expected = (
                    datetime.combine(day.date, time(0), zone), datetime.combine(tomorrow, time(0), zone),
                    datetime.combine(day.date, time(7), zone), datetime.combine(day.date, time(19), zone),
                    datetime.combine(day.date, time(19), zone), datetime.combine(tomorrow, time(7), zone),
                )
                actual = (detail.start, detail.end, detail.daytime.start, detail.daytime.end,
                          detail.nighttime.start, detail.nighttime.end)
                if actual != expected:
                    raise WeatherDataError("Cached forecast intervals are invalid.")

    def to_json(self) -> str:
        payload = asdict(self)
        for day in payload["days"]:
            if day["forecast_detail"] is not None:
                for name in ("daytime", "nighttime"):
                    period = day["forecast_detail"][name]
                    if period["precipitation_type"] is None:
                        del period["precipitation_type"]
        return json.dumps(payload, default=_isoformat, ensure_ascii=False, allow_nan=False)

    @classmethod
    def from_json(cls, data: str) -> WeatherBundle:
        try:
            raw = json.loads(data, parse_constant=_reject_json_constant)
            if (type(raw) is not dict or type(raw.get("schema_version")) is not int
                    or raw["schema_version"] not in (1, SCHEMA_VERSION)):
                raise WeatherDataError("Unsupported weather bundle schema version.")
            if set(raw) != {"city", "timezone", "window_anchor_date", "generated_at", "days",
                            "attribution", "schema_version"}:
                raise WeatherDataError("Invalid weather bundle fields.")
            if raw["schema_version"] == 1:
                # Version 1 used this label only for the QWeather Time Machine days.
                for day in raw["days"]:
                    if day["day_role"] == "history":
                        if day["data_kind"] != "reanalysis":
                            raise WeatherDataError("Invalid version 1 historical weather label.")
                        day["data_kind"] = "historical"
                raw["schema_version"] = SCHEMA_VERSION
            zone = ZoneInfo(raw["timezone"])
            attribution = raw["attribution"]
            for key in ("history_sources", "history_licenses", "forecast_attributions"):
                attribution[key] = _string_tuple(attribution[key])
            return cls(
                city=raw["city"], timezone=raw["timezone"],
                window_anchor_date=date.fromisoformat(raw["window_anchor_date"]),
                generated_at=_aware_time(raw["generated_at"]),
                days=tuple(_day_from_dict(day, zone, allow_partial=cls.allow_partial_forecasts)
                           for day in raw["days"]),
                attribution=Attribution(**attribution), schema_version=raw["schema_version"],
            )
        except WeatherDataError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            raise WeatherDataError("Invalid weather bundle JSON.") from None


class V2WeatherBundle(WeatherBundle):
    """Six-day V2 weather with explicit missing forecast temperatures, isolated from V1."""

    __slots__ = ()
    allow_partial_forecasts = True


def _reject_json_constant(_value: str) -> None:
    raise WeatherDataError("Non-finite weather value is invalid.")


def _string_tuple(value) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise WeatherDataError("Invalid weather attribution list.")
    return tuple(value)


def _isoformat(value: date | Decimal) -> str:
    return str(value) if isinstance(value, Decimal) else value.isoformat()


def _aware_time(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise WeatherDataError("Weather timestamps must include a timezone.")
    return value


def _day_from_dict(raw: dict, zone: ZoneInfo, *, allow_partial: bool = False) -> DailyWeather:
    raw["date"] = date.fromisoformat(raw["date"])
    raw["fetched_at"] = _aware_time(raw["fetched_at"])
    raw["condition"] = Condition(**raw["condition"])
    if allow_partial:
        for field in ("temp_max_c", "temp_min_c"):
            if raw[field] is not None:
                raw[field] = exact_temperature(raw[field])
    if (history := raw["history_detail"]) is not None:
        hours = []
        for hour in history["hours"]:
            hour["time"] = _aware_time(hour["time"]).astimezone(zone)
            hour["condition"] = Condition(**hour["condition"])
            hours.append(HistoryHour(**hour))
        history["hours"] = tuple(hours)
        history["representative_condition"] = Condition(**history["representative_condition"])
        for key in ("sources", "licenses"):
            history[key] = _string_tuple(history[key])
        history["condition_counts"] = tuple(tuple(item) for item in history["condition_counts"])
        raw["history_detail"] = HistoryDetail(**history)
    if (forecast := raw["forecast_detail"]) is not None:
        for key in ("start", "end"):
            forecast[key] = _aware_time(forecast[key]).astimezone(zone)
        for key in ("daytime", "nighttime"):
            period = forecast[key]
            period["start"] = _aware_time(period["start"]).astimezone(zone)
            period["end"] = _aware_time(period["end"]).astimezone(zone)
            period["condition"] = Condition(**period["condition"])
            forecast[key] = ForecastPeriod(**period)
        raw["forecast_detail"] = ForecastDetail(**forecast)
    day_type = V2ForecastWeather if allow_partial and raw["data_kind"] == "forecast" else DailyWeather
    return day_type(**raw)
