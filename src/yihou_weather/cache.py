"""Owner-only, atomic storage for complete weather bundles."""

from __future__ import annotations

import fcntl
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from .models import WeatherBundle, WeatherDataError

DEFAULT_CACHE_DIR = Path.home() / ".local/share/yihou-weather/cache"
PRIMARY = "weather_bundle.json"
PREVIOUS = "weather_bundle.previous.json"
MAX_BYTES = 1024 * 1024
FRESH_AGE = timedelta(hours=3)
EXPIRED_AGE = timedelta(hours=12)


class CacheAccessError(RuntimeError):
    """Cache permissions or file ownership prevent safe use."""


class CacheWriteError(RuntimeError):
    """A valid cache could not be written."""


class CacheStatus(StrEnum):
    FRESH = "fresh"
    DELAYED = "delayed"
    EXPIRED = "expired"
    WINDOW_STALE = "window_stale"
    UNAVAILABLE = "unavailable"
    CLOCK_INVALID = "clock_invalid"


@dataclass(frozen=True, slots=True)
class CachedWeather:
    status: CacheStatus
    bundle: WeatherBundle | None = None
    source: Literal["primary", "previous"] | None = None
    age: timedelta | None = None
    written_at: datetime | None = None

    @property
    def allows_advice(self) -> bool:
        return self.bundle is not None and self.status in (CacheStatus.FRESH, CacheStatus.DELAYED)


def complete_weather(bundle: WeatherBundle) -> bool:
    return all(day.temp_max_c is not None and day.temp_min_c is not None for day in bundle.days)


class WeatherCache:
    def __init__(self, directory: Path = DEFAULT_CACHE_DIR, *, bundle_type: type[WeatherBundle] = WeatherBundle):
        self.directory = directory
        self.bundle_type = bundle_type

    @contextmanager
    def _directory(self, *, create: bool = False):
        try:
            if create:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if create:
                raise CacheAccessError("Cannot create the weather cache directory.") from None
            yield None
            return
        except OSError:
            raise CacheAccessError("Cannot safely open the weather cache directory.") from None
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise CacheAccessError("Weather cache directory must be owned by the current user with mode 0700.")
            yield fd
        finally:
            os.close(fd)

    def _read_entry(self, directory_fd: int, name: str) -> tuple[WeatherBundle, bytes, int] | None:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise CacheAccessError("Cannot safely open a weather cache file.") from None
        try:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600):
                    raise CacheAccessError("Weather cache files must be regular, owner-only files with mode 0600.")
                data = stream.read(MAX_BYTES + 1)
        except OSError:
            raise CacheAccessError("Cannot read a weather cache file.") from None
        if len(data) > MAX_BYTES:
            return None
        try:
            return self.bundle_type.from_json(data.decode("utf-8")), data, info.st_mtime_ns
        except (UnicodeError, WeatherDataError):
            return None

    def read(self, *, now: datetime, city: str | None = None, prefer_complete: bool = False) -> CachedWeather:
        selected = None
        with self._directory() as fd:
            if fd is not None:
                for name, source in ((PRIMARY, "primary"), (PREVIOUS, "previous")):
                    entry = self._read_entry(fd, name)
                    if entry is not None and (city is None or entry[0].city == city):
                        candidate = _classify(entry[0], now, source, entry[2])
                        if not prefer_complete or candidate.allows_advice and complete_weather(entry[0]):
                            return candidate
                        if selected is None:
                            selected = candidate
        if selected is not None:
            return selected
        status = CacheStatus.CLOCK_INVALID if now.utcoffset() is None else CacheStatus.UNAVAILABLE
        return CachedWeather(status)

    @contextmanager
    def _staged(self, fd: int, data: bytes, written_ns: int | None = None):
        number, path = tempfile.mkstemp(prefix=".weather-", dir=f"/proc/self/fd/{fd}")
        temporary_name = Path(path).name
        try:
            with os.fdopen(number, "wb") as stream:
                stream.write(data)
                stream.flush()
                if written_ns is not None:
                    os.utime(stream.fileno(), ns=(written_ns, written_ns))
                os.fsync(stream.fileno())
            yield temporary_name
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary_name, dir_fd=fd)

    def write(self, bundle: WeatherBundle, *, before_publish: Callable[[], object] | None = None) -> None:
        data = (bundle.to_json() + "\n").encode("utf-8")
        if len(data) > MAX_BYTES:
            raise CacheWriteError("Weather bundle exceeds the cache size limit.")
        self.bundle_type.from_json(data.decode("utf-8"))
        try:
            with self._directory(create=True) as fd:
                # Serialize writers without adding a lock file to the cache.
                fcntl.flock(fd, fcntl.LOCK_EX)
                primary = self._read_entry(fd, PRIMARY)
                previous = self._read_entry(fd, PREVIOUS)
                if primary is not None:
                    if (primary[0].city == bundle.city and primary[0].timezone == bundle.timezone
                            and primary[0].generated_at > bundle.generated_at):
                        raise CacheWriteError("A newer weather bundle is already cached.")
                keep_complete = (
                    self.bundle_type.allow_partial_forecasts
                    and primary is not None and not complete_weather(primary[0])
                    and previous is not None and complete_weather(previous[0])
                    and previous[0].city == primary[0].city == bundle.city
                    and previous[0].timezone == primary[0].timezone == bundle.timezone
                    and previous[0].window_anchor_date == primary[0].window_anchor_date
                )
                rollback = self._staged(fd, primary[1], primary[2]) if primary is not None else nullcontext()
                with rollback as old, self._staged(fd, data) as new:
                    if primary is not None and not keep_complete:
                        with self._staged(fd, primary[1], primary[2]) as backup:
                            os.replace(backup, PREVIOUS, src_dir_fd=fd, dst_dir_fd=fd)
                        os.fsync(fd)
                    if before_publish is not None:
                        before_publish()
                    os.replace(new, PRIMARY, src_dir_fd=fd, dst_dir_fd=fd)
                    try:
                        os.fsync(fd)
                    except OSError:
                        # Publication is only successful after the directory is synced.
                        if old is None:
                            os.unlink(PRIMARY, dir_fd=fd)
                        else:
                            os.replace(old, PRIMARY, src_dir_fd=fd, dst_dir_fd=fd)
                        with suppress(OSError):
                            os.fsync(fd)
                        raise
        except OSError:
            raise CacheWriteError("Cannot atomically write the weather cache.") from None


def _classify(bundle: WeatherBundle, now: datetime, source: Literal["primary", "previous"],
              written_ns: int) -> CachedWeather:
    written_at = datetime.fromtimestamp(written_ns / 1_000_000_000, UTC)
    if now.utcoffset() is None:
        return CachedWeather(CacheStatus.CLOCK_INVALID, bundle, source, written_at=written_at)
    age = now.astimezone(UTC) - bundle.generated_at.astimezone(UTC)
    if age < timedelta(0):
        status = CacheStatus.CLOCK_INVALID
    elif now.astimezone(ZoneInfo(bundle.timezone)).date() != bundle.window_anchor_date:
        status = CacheStatus.WINDOW_STALE
    elif age > EXPIRED_AGE:
        status = CacheStatus.EXPIRED
    elif age > FRESH_AGE:
        status = CacheStatus.DELAYED
    else:
        status = CacheStatus.FRESH
    return CachedWeather(status, bundle, source, age, written_at)
