"""Refresh a complete window once and retain the last usable cache on failure."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from .cache import CacheAccessError, CacheStatus, CacheWriteError, CachedWeather, WeatherCache
from .config import Config, ConfigError
from .models import WeatherDataError
from .qweather import (
    AccessDeniedError,
    AuthenticationError,
    NetworkError,
    ProtocolError,
    QuotaError,
    RequestBudgetError,
    ServerError,
    WindowChangedError,
    fetch_weather,
)


class RefreshFailure(StrEnum):
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    QUOTA = "quota"
    NETWORK = "network"
    SERVER = "server"
    PROTOCOL = "protocol"
    REQUEST_BUDGET = "request_budget"
    WINDOW_CHANGED = "window_changed"
    CLOCK_INVALID = "clock_invalid"
    CONFIGURATION = "configuration"
    INVALID_WEATHER = "invalid_weather"
    CACHE_ACCESS = "cache_access"
    CACHE_WRITE = "cache_write"


_FAILURES = {
    AuthenticationError: RefreshFailure.AUTHENTICATION,
    AccessDeniedError: RefreshFailure.PERMISSION,
    QuotaError: RefreshFailure.QUOTA,
    NetworkError: RefreshFailure.NETWORK,
    ServerError: RefreshFailure.SERVER,
    ProtocolError: RefreshFailure.PROTOCOL,
    RequestBudgetError: RefreshFailure.REQUEST_BUDGET,
    WindowChangedError: RefreshFailure.WINDOW_CHANGED,
    ConfigError: RefreshFailure.CONFIGURATION,
    WeatherDataError: RefreshFailure.INVALID_WEATHER,
    CacheAccessError: RefreshFailure.CACHE_ACCESS,
    CacheWriteError: RefreshFailure.CACHE_WRITE,
}


@dataclass(frozen=True, slots=True)
class RefreshResult:
    weather: CachedWeather
    failure: RefreshFailure | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def refresh_weather(
    config: Config,
    cache: WeatherCache,
    *,
    clock: Callable[[], datetime] = _utc_now,
    max_requests: int = 4,
) -> RefreshResult:
    started = clock()
    zone = ZoneInfo(config.timezone)

    def fallback(reason: RefreshFailure, now: datetime) -> RefreshResult:
        if reason == RefreshFailure.CACHE_ACCESS:
            return RefreshResult(CachedWeather(CacheStatus.UNAVAILABLE), reason)
        try:
            data = cache.read(now=now, city=config.city)
        except CacheAccessError:
            return RefreshResult(CachedWeather(CacheStatus.UNAVAILABLE), RefreshFailure.CACHE_ACCESS)
        if reason == RefreshFailure.CLOCK_INVALID:
            data = CachedWeather(CacheStatus.CLOCK_INVALID, data.bundle, data.source, data.age)
        return RefreshResult(data, reason)

    if started.utcoffset() is None:
        return fallback(RefreshFailure.CLOCK_INVALID, started)
    anchor = started.astimezone(zone).date()
    last = started.astimezone(UTC)

    def checked_clock() -> datetime:
        nonlocal last
        observed = clock()
        if observed.utcoffset() is None or observed.astimezone(UTC) < last:
            raise _ClockChangedError
        last = observed.astimezone(UTC)
        if observed.astimezone(zone).date() != anchor:
            raise WindowChangedError
        return observed

    try:
        cached = cache.read(now=started, city=config.city)
        if cached.status == CacheStatus.CLOCK_INVALID:
            return RefreshResult(cached, RefreshFailure.CLOCK_INVALID)
        bundle = fetch_weather(config, clock=checked_clock, max_requests=max_requests)
        if bundle.city != config.city or bundle.timezone != config.timezone:
            raise WeatherDataError("Weather location does not match the refresh configuration.")
        if bundle.window_anchor_date != anchor:
            raise WindowChangedError
        finished = checked_clock()
        if not started.astimezone(UTC) <= bundle.generated_at.astimezone(UTC) <= finished.astimezone(UTC):
            raise _ClockChangedError
        cache.write(bundle, before_publish=checked_clock)
        return RefreshResult(cache.read(now=checked_clock(), city=config.city))
    except _ClockChangedError:
        return fallback(RefreshFailure.CLOCK_INVALID, clock())
    except tuple(_FAILURES) as exc:
        return fallback(_FAILURES[type(exc)], clock())


class _ClockChangedError(RuntimeError):
    pass
