"""Fetch a six-day weather window from 和风天气 (QWeather).

The provider's attribution requirements apply to weather data obtained here:
https://dev.qweather.com/docs/terms/attribution/
"""

from __future__ import annotations

import math
import re
import socket
import ssl
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from zoneinfo import ZoneInfo

import requests
from urllib3 import exceptions as transport

from .auth import create_token
from .config import Config
from .models import (
    DAY_ROLES,
    Attribution,
    Condition,
    DailyWeather,
    DayRole,
    ForecastDetail,
    ForecastPeriod,
    HistoryDetail,
    HistoryHour,
    V2ForecastWeather,
    WeatherBundle,
    WeatherDataError,
    exact_temperature,
    window_dates,
)

TIMEOUT = (5, 15)


class QWeatherError(RuntimeError):
    """A request failed before a complete weather bundle could be returned."""


class AuthenticationError(QWeatherError):
    pass


class AccessDeniedError(QWeatherError):
    pass


class QuotaError(QWeatherError):
    pass


class NetworkError(QWeatherError):
    pass


class ServerError(QWeatherError):
    pass


class ProtocolError(QWeatherError):
    pass


class RequestBudgetError(QWeatherError):
    pass


class WindowChangedError(QWeatherError):
    pass


@dataclass(frozen=True, slots=True)
class RequestPolicy:
    refresh_id: str
    reserve: Callable[[], int]
    record: Callable[[dict], None]
    wait: Callable[[float], bool]


@dataclass(slots=True)
class RequestResult:
    http_status: int | None = None
    business_status: int | None = None
    error_category: str | None = None
    exception_type: str | None = None
    retryable: bool = False


RETRY_DELAY = 2.0


def _network_result(error, result: RequestResult) -> None:
    # Requests can wrap urllib3 errors in MaxRetryError.reason or args.
    pending = [error]
    seen = set()
    chain = []
    while pending:
        exc = pending.pop()
        if not isinstance(exc, BaseException) or id(exc) in seen:
            continue
        seen.add(id(exc))
        chain.append(exc)
        pending.extend((*exc.args, exc.__cause__, exc.__context__,
                        getattr(exc, "reason", None), getattr(exc, "_reason", None)))

    def pick(types):
        return next((item for item in reversed(chain) if isinstance(item, types)), None)

    dns = pick((socket.gaierror, transport.NameResolutionError))
    tls = pick((requests.exceptions.SSLError, transport.SSLError, ssl.SSLError))
    connection = pick((transport.NewConnectionError, ConnectionError, requests.exceptions.ProxyError))
    connect_timeout = pick((requests.exceptions.ConnectTimeout, transport.ConnectTimeoutError))
    read_timeout = pick((requests.exceptions.ReadTimeout, transport.ReadTimeoutError))
    if dns is not None:
        cause = pick(socket.gaierror)
        kind, retryable, underlying = "DNS_FAILURE", bool(cause and cause.errno == socket.EAI_AGAIN), cause or dns
    elif tls is not None:
        kind, retryable, underlying = "TLS_ERROR", False, tls
    elif read_timeout is not None:
        kind, retryable, underlying = "READ_TIMEOUT", True, read_timeout
    elif connection is not None:
        transient = pick((ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
        kind, retryable, underlying = "CONNECTION_ERROR", transient is not None, transient or connection
    elif connect_timeout is not None:
        kind, retryable, underlying = "CONNECT_TIMEOUT", True, connect_timeout
    elif (generic_connection := pick((requests.exceptions.ConnectionError,
                                      transport.ProtocolError))) is not None:
        kind, retryable, underlying = "CONNECTION_ERROR", False, generic_connection
    else:
        kind, retryable, underlying = "UNKNOWN_NETWORK_ERROR", False, error
    result.error_category, result.retryable, result.exception_type = kind, retryable, type(underlying).__name__


def _status_result(result: RequestResult, code: int, *, business: bool = False) -> None:
    if code == 200:
        return
    if code == 408:
        result.error_category = "BUSINESS_408" if business else "HTTP_408"
        result.retryable = True
    elif code == 429:
        result.error_category = "RATE_LIMIT"
    elif code in (401, 403):
        result.error_category = "AUTH_ERROR"
    elif code == 402:
        result.error_category = "QUOTA_ERROR"
    elif 500 <= code <= 599:
        result.error_category = "BUSINESS_5XX" if business else "HTTP_5XX"
    else:
        result.error_category = "INVALID_RESPONSE"
    _check_status(code)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def fetch_weather(
    config: Config,
    *,
    max_requests: int = 4,
    clock: Callable[[], datetime] = _utc_now,
    bundle_type: type[WeatherBundle] = WeatherBundle,
    previous_history: WeatherBundle | None = None,
    request_policy: RequestPolicy | None = None,
) -> WeatherBundle:
    """Fetch two historical days and four forecast days, or fail as a unit."""
    if type(max_requests) is not int or max_requests < 1:
        raise ValueError("The request budget must be a positive integer.")
    zone = ZoneInfo(config.timezone)
    started_at = clock()
    if started_at.utcoffset() is None:
        raise ValueError("The weather clock must return a timezone-aware datetime.")
    anchor = started_at.astimezone(zone).date()
    dates = window_dates(anchor)
    retained = {}
    if (bundle_type.allow_partial_forecasts and previous_history is not None
            and previous_history.city == config.city and previous_history.timezone == zone.key
            and 0 <= (anchor - previous_history.window_anchor_date).days <= 1
            and previous_history.generated_at <= started_at):
        retained = {day.date: day for day in previous_history.days[:2]
                    if day.temp_max_c is not None and day.temp_min_c is not None
                    and day.fetched_at <= started_at
                    and (anchor - day.fetched_at.astimezone(zone).date()).days <= 1}
    token = create_token(config, now=started_at)
    remaining = max_requests

    def checked_time() -> datetime:
        now = clock()
        if now.utcoffset() is None:
            raise ValueError("The weather clock must return a timezone-aware datetime.")
        if now.astimezone(zone).date() != anchor:
            raise WindowChangedError("The local day changed during fetch. Discard the window and fetch again.")
        return now.astimezone(UTC)

    with requests.Session() as session:
        session.trust_env = False
        if request_policy is not None:
            session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))

        def fetch(endpoint, path, params, validate, *, reserve_after):
            nonlocal remaining
            for attempt in (1, 2):
                started = checked_time()
                if remaining == 0:
                    raise RequestBudgetError("The QWeather request budget has been exhausted.")
                remaining = (remaining - 1 if request_policy is None else
                             max_requests - request_policy.reserve())
                outcome = RequestResult()
                started_mono = monotonic()
                event = dict(refresh_id=request_policy.refresh_id if request_policy else None,
                             endpoint=endpoint, attempt=attempt, started_at=started.isoformat(),
                             consumed=max_requests - remaining, remaining=remaining)
                if endpoint == "history":
                    event["history_date"] = params["date"]
                if request_policy:
                    request_policy.record(dict(event, event="qweather_request_started"))
                error = None
                finished = False
                try:
                    data = _request(session, config.api_host, token, path, params, result=outcome,
                                    exact=bundle_type.allow_partial_forecasts, tracked=request_policy is not None)
                    fetched_at = checked_time()
                    value = validate(data, fetched_at)
                    finished = True
                    return value
                except (QWeatherError, WeatherDataError) as exc:
                    error = exc
                    if not (request_policy and outcome.retryable and attempt == 1
                            and remaining > reserve_after):
                        raise
                finally:
                    if request_policy:
                        error_category = outcome.error_category
                        if not finished and error_category is None:
                            if error is None:
                                error_category = "INTERNAL_ERROR"
                            else:
                                error_category = ("WINDOW_CHANGED" if isinstance(error, WindowChangedError)
                                                  else "INVALID_RESPONSE")
                        request_policy.record(dict(event, event="qweather_request_finished",
                            elapsed_ms=round((monotonic() - started_mono) * 1000, 2),
                            http_status=outcome.http_status, business_status=outcome.business_status,
                            result="ok" if finished else "error", error_category=error_category,
                            exception_type=outcome.exception_type or (type(error).__name__ if error else None)))
                if request_policy.wait(RETRY_DELAY):
                    raise error

        missing_history = sum(day not in retained for day in dates[:2])
        query = {"location": config.city, "range": "cn", "lang": "zh"}
        if config.city.removesuffix("市") == "杭州":
            query["adm"] = "浙江"
        location_id, lat, lon = fetch("geo", "/geo/v2/city/lookup", query,
                                     lambda data, _: _city_location(data, config),
                                     reserve_after=missing_history + 1)
        history = []
        for day in dates[:2]:
            if day in retained:
                history.append(retained[day])
                continue
            missing_history -= 1
            history.append(fetch("history", "/v7/historical/weather", {
                "location": location_id, "date": day.strftime("%Y%m%d"), "lang": "zh", "unit": "m",
            }, lambda data, fetched_at: _historical_day(data, day, fetched_at, zone,
                                                       exact=bundle_type.allow_partial_forecasts),
                reserve_after=missing_history + 1))
        days, attributions, tag = fetch("forecast", f"/weather/v1/daily/{lat}/{lon}", {
            "days": 4, "localTime": "true", "lang": "zh",
        }, lambda data, fetched_at: _forecasts(data, dates[2:], fetched_at, zone,
                                               allow_partial=bundle_type.allow_partial_forecasts),
            reserve_after=0)
        generated_at = checked_time()

    return bundle_type(
        city=config.city, timezone=zone.key, window_anchor_date=anchor, generated_at=generated_at,
        days=tuple(history) + days,
        attribution=Attribution(
            history_sources=tuple(dict.fromkeys(source for day in history for source in day.history_detail.sources)),
            history_licenses=tuple(dict.fromkeys(license_ for day in history for license_ in day.history_detail.licenses)),
            forecast_attributions=attributions, forecast_tag=tag,
        ),
    )


def _check_status(code: int) -> None:
    if code == 401:
        raise AuthenticationError("QWeather rejected the authentication.")
    if code == 403:
        raise AccessDeniedError("The QWeather credential lacks access to this endpoint.")
    if code in (402, 429):
        raise QuotaError("The QWeather quota, rate limit or billing status prevented the request.")
    if code == 408:
        raise NetworkError("The QWeather request timed out.")
    if 500 <= code <= 599:
        raise ServerError(f"QWeather service error ({code}).")
    if 300 <= code <= 399:
        raise ProtocolError("QWeather returned a redirect.")
    if code != 200:
        raise ProtocolError(f"Unexpected QWeather status ({code}).")


def _request(session: requests.Session, host: str, token: str, path: str, params: dict, *,
             result: RequestResult, exact: bool = False, tracked: bool = False) -> dict:
    options = {"stream": True} if tracked else {}
    try:
        with session.get(
            f"https://{host}{path}", params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=TIMEOUT, verify=True, allow_redirects=False, **options,
        ) as response:
            result.http_status = response.status_code
            if not tracked:
                _check_status(result.http_status)
            try:
                data = response.json(parse_float=Decimal) if exact else response.json()
            except ValueError as exc:
                _status_result(result, result.http_status)
                result.exception_type = type(exc).__name__
                raise ProtocolError("QWeather returned invalid JSON.") from None
    except requests.exceptions.RequestException as exc:
        if result.http_status is not None:
            _status_result(result, result.http_status)
        _network_result(exc, result)
        raise NetworkError("Could not complete the QWeather HTTPS request.") from None

    code = None
    if isinstance(data, dict):
        code = data.get("code", data.get("status"))
        if code is None and isinstance(data.get("error"), dict):
            code = data["error"].get("status")
        if type(code) in (str, int) and re.fullmatch(r"[0-9]{3}", str(code)):
            result.business_status = int(code)
    _status_result(result, result.http_status)
    if not isinstance(data, dict):
        raise ProtocolError("QWeather returned a non-object response.")
    if result.business_status is not None:
        _status_result(result, result.business_status, business=True)
    elif code is not None:
        raise ProtocolError("QWeather returned an invalid business status.")
    elif not path.startswith("/weather/v1/daily/"):
        raise ProtocolError("QWeather did not return a business status for this endpoint.")
    return data


def _field(data: dict, key: str, expected: type):
    value = data.get(key)
    if not isinstance(value, expected):
        raise WeatherDataError(f"Missing or invalid QWeather field: {key}.")
    return value


def _number(value, label: str, *, optional: bool = False) -> float | None:
    if value is None and optional:
        return None
    if type(value) in (int, float, str, Decimal):
        try:
            value = float(value)
            if math.isfinite(value):
                return value
        except (ValueError, OverflowError):
            pass
    raise WeatherDataError(f"Missing or invalid QWeather number: {label}.")


def _text(value, label: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if isinstance(value, str) and value.strip():
        return value
    raise WeatherDataError(f"Missing or invalid QWeather text: {label}.")


def _optional_int(value, label: str, *, upper: int) -> int | None:
    value = _number(value, label, optional=True)
    if value is None:
        return None
    if not value.is_integer() or not 0 <= value <= upper:
        raise WeatherDataError(f"Invalid QWeather range: {label}.")
    return int(value)


def _strings(values, label: str) -> tuple[str, ...]:
    if not isinstance(values, list):
        raise WeatherDataError(f"Missing or invalid QWeather list: {label}.")
    return tuple(_text(value, label) for value in values)


def _city_location(data: dict, config: Config) -> tuple[str, str, str]:
    city = config.city.removesuffix("市")
    matches = []
    for entry in _field(data, "location", list):
        if not isinstance(entry, dict):
            continue
        if (entry.get("name") in (city, f"{city}市") and entry.get("adm2") in (city, f"{city}市")
                and entry.get("type") == "city" and entry.get("country") == "中国"
                and entry.get("tz") == config.timezone
                and (city != "杭州" or entry.get("adm1") in ("浙江", "浙江省"))):
            matches.append(entry)
    if len(matches) != 1:
        raise WeatherDataError("QWeather did not uniquely identify the requested city-level location.")
    match = matches[0]
    location_id = _text(match.get("id"), "location.id")
    if not re.fullmatch(r"[0-9]+", location_id):
        raise WeatherDataError("QWeather returned an invalid location ID.")
    coords = []
    for key, limit in (("lat", 90), ("lon", 180)):
        try:
            value = Decimal(str(match.get(key)))
            if not value.is_finite() or abs(value) > limit:
                raise InvalidOperation
            coords.append(f"{value:.2f}")
        except (InvalidOperation, ValueError):
            raise WeatherDataError("QWeather returned invalid city coordinates.") from None
    return location_id, coords[0], coords[1]


def _timestamp(value, zone: ZoneInfo) -> datetime:
    if not isinstance(value, str) or len(value) < 16:
        raise WeatherDataError("Missing or invalid QWeather timestamp.")
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise WeatherDataError("Missing or invalid QWeather timestamp.") from None
    if moment.utcoffset() is None:
        # Historical responses may use an offset-less local time.
        return moment.replace(tzinfo=zone)
    return moment.astimezone(zone)


def _historical_day(data: dict, day: date, fetched_at: datetime, zone: ZoneInfo, *, exact: bool = False) -> DailyWeather:
    daily = _field(data, "weatherDaily", dict)
    if daily.get("date") != day.isoformat():
        raise WeatherDataError("Historical daily date does not match the requested date.")
    hours = []
    for item in _field(data, "weatherHourly", list):
        if not isinstance(item, dict):
            raise WeatherDataError("Invalid historical hourly record.")
        speed = _number(item.get("windSpeed"), "windSpeed", optional=True)
        hours.append(HistoryHour(
            time=_timestamp(item.get("time"), zone),
            condition=Condition(_text(item.get("text"), "text"), _text(item.get("icon"), "icon", optional=True)),
            temp_c=_number(item.get("temp"), "temp", optional=True),
            humidity_pct=_number(item.get("humidity"), "humidity", optional=True),
            precip_mm=_number(item.get("precip"), "precip", optional=True),
            pressure_hpa=_number(item.get("pressure"), "pressure", optional=True),
            wind_speed_kmh=speed, wind_speed_ms=None if speed is None else speed / 3.6,
            wind_scale=_text(item.get("windScale"), "windScale", optional=True),
            wind_direction=_text(item.get("windDir"), "windDir", optional=True),
            wind_degree=_optional_int(item.get("wind360"), "wind360", upper=360),
        ))
    hours.sort(key=lambda item: item.time)
    expected = tuple(datetime.combine(day, time(hour), zone) for hour in range(24))
    if tuple(item.time for item in hours) != expected:
        raise WeatherDataError("Historical weather must cover 24 unique consecutive local hours.")

    # Counter preserves chronological insertion order, so a tie uses the earliest observation.
    counts = Counter(hour.condition.text for hour in hours)
    label = max(counts, key=counts.__getitem__)
    representative = next(hour.condition for hour in hours if hour.condition.text == label)
    speeds = [hour.wind_speed_ms for hour in hours if hour.wind_speed_ms is not None]
    refer = _field(data, "refer", dict)
    detail = HistoryDetail(
        precip_mm=_number(daily.get("precip"), "weatherDaily.precip"), hours=tuple(hours),
        representative_condition=representative, condition_counts=tuple(counts.items()),
        wind_min_ms=min(speeds, default=None), wind_max_ms=max(speeds, default=None),
        wind_sample_count=len(speeds), sources=_strings(refer.get("sources"), "refer.sources"),
        licenses=_strings(refer.get("license"), "refer.license"),
    )
    return DailyWeather(
        date=day, day_role="history", data_kind="historical",
        temp_max_c=exact_temperature(daily.get("tempMax")) if exact else _number(daily.get("tempMax"), "weatherDaily.tempMax"),
        temp_min_c=exact_temperature(daily.get("tempMin")) if exact else _number(daily.get("tempMin"), "weatherDaily.tempMin"),
        condition=representative, fetched_at=fetched_at, history_detail=detail,
    )


def _measure(data: dict, key: str, unit: str, *, optional: bool = False,
             exact: bool = False) -> float | Decimal | None:
    if data.get(key) is None and optional:
        return None
    value = _field(data, key, dict)
    if value.get("unit") != unit:
        raise WeatherDataError(f"Unexpected QWeather unit: {key}.")
    if exact and (value.get("value") is not None or not optional):
        return exact_temperature(value.get("value"))
    return _number(value.get("value"), key, optional=optional)


def _forecast_period(data: dict, zone: ZoneInfo, *, v2: bool = False) -> ForecastPeriod:
    condition = _field(data, "condition", dict)
    precipitation = {} if data.get("precipitation") is None else _field(data, "precipitation", dict)
    wind = {} if data.get("wind") is None else _field(data, "wind", dict)
    direction = wind.get("direction")
    if direction is None:
        direction = {}
    elif not isinstance(direction, dict):
        raise WeatherDataError("Invalid QWeather forecast wind direction.")
    probability = _number(precipitation.get("probability"), "precipitation.probability", optional=True)
    if probability is not None and not 0 <= probability <= 1:
        raise WeatherDataError("Forecast precipitation probability must be between 0 and 1.")
    return ForecastPeriod(
        start=_timestamp(data.get("forecastStartTime"), zone),
        end=_timestamp(data.get("forecastEndTime"), zone),
        condition=Condition(_text(condition.get("text"), "condition.text"),
                            _text(condition.get("code"), "condition.code", optional=v2)),
        precip_mm=_measure(precipitation, "amount", "mm", optional=True), precip_probability=probability,
        wind_speed_ms=_measure(wind, "speed", "m/s", optional=True),
        wind_gust_ms=_measure(data, "windGustMax", "m/s", optional=True),
        wind_scale=_optional_int(wind.get("scale"), "wind.scale", upper=12),
        wind_compass=_text(direction.get("compass"), "wind.direction.compass", optional=True),
        wind_degree=_optional_int(direction.get("degree"), "wind.direction.degree", upper=359),
        precipitation_type=_text(precipitation.get("type"), "precipitation.type", optional=True) if v2 else None,
    )


def _forecast_day(data: dict, day: date, role: DayRole, fetched_at: datetime, zone: ZoneInfo, *,
                  allow_partial: bool = False) -> DailyWeather:
    start = _timestamp(data.get("forecastStartTime"), zone)
    end = _timestamp(data.get("forecastEndTime"), zone)
    daytime = _forecast_period(_field(data, "daytime", dict), zone, v2=allow_partial)
    nighttime = _forecast_period(_field(data, "nighttime", dict), zone, v2=allow_partial)
    tomorrow = day + timedelta(days=1)
    expected = (
        datetime.combine(day, time(0), zone), datetime.combine(tomorrow, time(0), zone),
        datetime.combine(day, time(7), zone), datetime.combine(day, time(19), zone),
        datetime.combine(day, time(19), zone), datetime.combine(tomorrow, time(7), zone),
    )
    if (start, end, daytime.start, daytime.end, nighttime.start, nighttime.end) != expected:
        raise WeatherDataError("Forecast does not match the expected local date and daytime/nighttime intervals.")
    day_type = V2ForecastWeather if allow_partial else DailyWeather
    return day_type(
        date=start.date(), day_role=role, data_kind="forecast",
        temp_max_c=_measure(data, "temperatureMax", "°C", optional=allow_partial, exact=allow_partial),
        temp_min_c=_measure(data, "temperatureMin", "°C", optional=allow_partial, exact=allow_partial),
        condition=daytime.condition, fetched_at=fetched_at,
        forecast_detail=ForecastDetail(start, end, daytime, nighttime),
    )


def _forecasts(
    data: dict, dates: tuple[date, ...], fetched_at: datetime, zone: ZoneInfo, *, allow_partial: bool = False,
) -> tuple[tuple[DailyWeather, ...], tuple[str, ...], str | None]:
    rows = _field(data, "days", list)
    if len(rows) != len(dates) or any(not isinstance(row, dict) for row in rows):
        raise WeatherDataError("QWeather must supply four daily forecast records.")
    metadata = _field(data, "metadata", dict)
    attributions = _strings(metadata.get("attributions"), "metadata.attributions")
    if not attributions:
        raise WeatherDataError("QWeather forecast attribution is missing.")
    days = tuple(
        _forecast_day(row, day, role, fetched_at, zone, allow_partial=allow_partial)
        for row, day, role in zip(rows, dates, DAY_ROLES[2:], strict=True)
    )
    return days, attributions, _text(metadata.get("tag"), "metadata.tag", optional=True)
