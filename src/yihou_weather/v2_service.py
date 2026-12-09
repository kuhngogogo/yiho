"""Scheduled weather, cache, renderer and Cloud delivery orchestration."""

from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from .cache import CacheAccessError, CacheStatus, CacheWriteError, CachedWeather, WeatherCache
from .cloud_delivery import DeliveryStatus, Reason
from .config import ConfigError, read_private_file
from .models import V2WeatherBundle, WeatherDataError
from .outfit_composer import recommend_production_window
from .png import verify_png
from .qweather import QWeatherError, RequestBudgetError, WindowChangedError
from .render import render_production_v4_screen, render_unavailable_screen
from .state import StateError, atomic_write, run_lock

SHANGHAI = ZoneInfo("Asia/Shanghai")
STATE_DIR = Path.home() / ".local/state/yihou-weather-cloud"
REQUEST_BUDGET = 4

_WEATHER_STATE = dict(last_request=None, request_slot=None, last_weather=None, last_cache_commit=None,
                      last_recommendation=None, last_png=None, image_sha256=None, weather_failures=0,
                      weather_error=None, render_error=None, cache_status=None, cycle=None)
_CLOUD_STATE = dict(cloud_status=None, cloud_error=None, cloud_accepted_at=None)
_LEGACY_SDK_FIELDS = {"last_connect", "last_display", "display_sha256", "last_close", "in_flight",
                      "unknown_frames", "failed_sha256", "session", "delivery", "device_failures",
                      "device_error"}


def utc_now():
    return datetime.now(UTC)


def slot(now):
    local = now.astimezone(SHANGHAI)
    return f"{local.date()}T{local.hour // 3 * 3:02}"


class SlotRequestBudget:
    """Persist each reservation before HTTP under the Runtime's existing run lock."""

    def __init__(self, directory, refresh_id, clock):
        self.path = directory / "weather-request-budget.json"
        self.refresh_id = refresh_id
        self.clock = clock

    def reserve(self):
        if slot(self.clock()) != self.refresh_id:
            raise WindowChangedError("Weather request crossed a scheduling slot.")
        used = 0
        if self.path.exists() or self.path.is_symlink():
            try:
                record = json.loads(read_private_file(self.path, "V2 weather request budget"))
                saved_slot, used = record["slot"], record["used"]
                parsed = datetime.fromisoformat(saved_slot)
                if (saved_slot != slot(parsed.replace(tzinfo=SHANGHAI))
                        or type(used) is not int or not 1 <= used <= REQUEST_BUDGET):
                    raise ValueError
            except (ConfigError, ValueError, TypeError, KeyError, RecursionError):
                raise RequestBudgetError("Invalid V2 weather request budget.") from None
            if saved_slot > self.refresh_id:
                raise RequestBudgetError("Weather request budget belongs to a later slot.")
            if saved_slot < self.refresh_id:
                used = 0
        if used == REQUEST_BUDGET:
            raise RequestBudgetError("Weather request budget has been exhausted.")
        used += 1
        atomic_write(self.path, json.dumps(dict(slot=self.refresh_id, used=used)).encode())
        if slot(self.clock()) != self.refresh_id:
            raise WindowChangedError("Weather request crossed a scheduling slot.")
        return used


def read_state(directory):
    path = directory / "state.json"
    if not path.exists() and not path.is_symlink():
        return _WEATHER_STATE | _CLOUD_STATE
    try:
        state = json.loads(read_private_file(path, "runtime state"))
        if not isinstance(state, dict):
            raise ValueError
        if state.keys() == _WEATHER_STATE.keys() | _LEGACY_SDK_FIELDS:
            state = {key: state[key] for key in _WEATHER_STATE} | _CLOUD_STATE
        if state.keys() != _WEATHER_STATE.keys() | _CLOUD_STATE.keys():
            raise ValueError
        if type(state["weather_failures"]) is not int or state["weather_failures"] < 0:
            raise ValueError
        digest = state["image_sha256"]
        if digest is not None and (not isinstance(digest, str) or len(digest) != 64
                                   or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError
        if state["cloud_status"] not in (None, "blocked", *DeliveryStatus):
            raise ValueError
        if state["cloud_error"] not in (None, "invalid_delivery_state", "delivery_state_io",
                                        "invalid_delivery_frame", *Reason):
            raise ValueError
        accepted = state["cloud_accepted_at"]
        if accepted is not None and datetime.fromisoformat(accepted).utcoffset() is None:
            raise ValueError
        saved_slot = state["request_slot"]
        if saved_slot is not None:
            stamp = datetime.fromisoformat(saved_slot)
            if saved_slot != slot(stamp.replace(tzinfo=SHANGHAI)):
                raise ValueError
        return state
    except (ConfigError, ValueError, TypeError, RecursionError):
        raise StateError("Invalid runtime state.") from None


class Runtime:
    """One task lock. All I/O dependencies are chosen by the entry point."""

    def __init__(self, directory, provider, *, city="杭州", clock=utc_now, log=None):
        self.directory, self.provider, self.city, self.clock = directory, provider, city, clock
        self.cache = WeatherCache(directory / "cache", bundle_type=V2WeatherBundle)
        self.log = log
        self.state = {}
        self.saved = None
        self.picture = None
        self.digest = None

    def _save(self):
        encoded = (json.dumps(self.state, ensure_ascii=False, sort_keys=True) + "\n").encode()
        if encoded != self.saved:
            atomic_write(self.directory / "state.json", encoded)
            self.saved = encoded
            if self.log is not None:
                self.log(encoded.decode().strip())

    def _now(self):
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("V2 runtime requires a timezone-aware clock.")
        return now

    def _weather(self, now):
        current_slot = slot(now)
        try:
            raw = self.cache.read(now=now, city=self.city)
        except CacheAccessError:
            if self.state["weather_error"] != "cache_access":
                self.state["weather_failures"] += 1
            self.state["weather_error"] = "cache_access"
            return CachedWeather(CacheStatus.UNAVAILABLE)
        needs_refresh = (raw.status not in (CacheStatus.CLOCK_INVALID, CacheStatus.FRESH)
                         or raw.status == CacheStatus.FRESH and slot(raw.bundle.generated_at) != current_slot)
        last_slot = self.state["request_slot"]
        if needs_refresh and (last_slot is None or current_slot > last_slot):
            self.state.update(request_slot=current_slot, last_request=now.isoformat(), cycle=current_slot)
            self._save()  # A restart cannot keep spending the same slot's budget.
            error = None

            def check_window():
                observed = self._now()
                if observed < now or observed.astimezone(SHANGHAI).date() != now.astimezone(SHANGHAI).date():
                    raise WeatherDataError("Weather refresh crossed a local date or clock moved backwards.")
                return observed

            try:
                bundle = self.provider(now, raw.bundle)
                observed = check_window()
                if (not isinstance(bundle, V2WeatherBundle) or bundle.city != self.city
                        or bundle.timezone != SHANGHAI.key
                        or bundle.window_anchor_date != now.astimezone(SHANGHAI).date()
                        or bundle.generated_at > observed):
                    raise WeatherDataError("Invalid V2 snapshot identity or time.")
                bundle = V2WeatherBundle.from_json(bundle.to_json())
                self.state["last_weather"] = observed.isoformat()
                self._save()
                self.cache.write(bundle, before_publish=check_window)
                self.state["last_cache_commit"] = self._now().isoformat()
            except (CacheWriteError, CacheAccessError, OSError):
                error = "cache_write"
            except (WeatherDataError, QWeatherError, ConfigError) as exc:
                error = type(exc).__name__
            self.state["weather_error"] = error
            self.state["weather_failures"] = self.state["weather_failures"] + 1 if error else 0
        try:
            return self.cache.read(now=self._now(), city=self.city, prefer_complete=True)
        except CacheAccessError:
            self.state["weather_error"] = "cache_access"
            return CachedWeather(CacheStatus.UNAVAILABLE)

    def _render(self, weather):
        bundle = weather.bundle
        key = (weather.status, bundle.generated_at if bundle else None,
               weather.source, weather.written_at, self._now().astimezone(SHANGHAI).date())
        if key == self.picture:
            return
        self.digest = None
        try:
            records = recommend_production_window(weather)
            self.state["last_recommendation"] = self._now().isoformat() if records else self.state["last_recommendation"]
            if records:
                image = render_production_v4_screen(bundle, records, status=weather.status)
            else:
                image = render_unavailable_screen(status=weather.status, city=self.city,
                                                  current_date=key[-1],
                                                  last_updated=bundle.generated_at if bundle else None)
            with BytesIO() as stream:
                image.save(stream, format="PNG")
                path = self.directory / "latest.png"
                atomic_write(path, stream.getvalue(), validate=verify_png)
            self.digest = verify_png(path)
            self.picture = key
            self.state.update(last_png=self._now().isoformat(), image_sha256=self.digest, render_error=None)
        except (OSError, ValueError, RuntimeError) as exc:
            self.state["render_error"] = type(exc).__name__

    def run(self, *, wait=None, delivery=None):
        """Run once or serve until stop. Keep cache, rendering and delivery under one lock."""
        with run_lock(self.directory):
            self.state = read_state(self.directory)
            self.saved = self.picture = self.digest = None
            self._loop(wait, delivery)
            return dict(self.state)

    def _cycle(self):
        weather = self._weather(self._now())
        self.state.update(cache_status=weather.status, cycle=slot(self._now()))
        self._render(weather)
        self._save()

    def _loop(self, wait, delivery):
        while wait is None or not wait(0):
            self._cycle()
            if delivery is not None and self.digest and (wait is None or not wait(0)):
                self._deliver(delivery)
            if wait is None or wait(2):
                return

    def _deliver(self, delivery):
        try:
            record = delivery.send(self.directory / "latest.png", self.digest)
        except StateError:
            self.state.update(cloud_status="blocked", cloud_error="invalid_delivery_state")
        except OSError:
            self.state.update(cloud_status="blocked", cloud_error="delivery_state_io")
        except ValueError:
            self.state.update(cloud_status="blocked", cloud_error="invalid_delivery_frame")
        else:
            self.state.update(cloud_status=record.status, cloud_error=record.reason,
                              cloud_accepted_at=record.cloud_accepted_at)
        self._save()
