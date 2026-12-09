"""Isolated V2 dry runs. No production service, push interface, or live provider is wired in."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from .cache import CacheStatus, WeatherCache
from .models import V2WeatherBundle, WeatherBundle, WeatherDataError
from .outfit_composer import recommend_production_window
from .render import render_production_v4_screen, render_unavailable_screen


class DryRunProviderUnavailable(RuntimeError):
    """The isolated provider could not supply a fresh test snapshot."""


@dataclass(frozen=True, slots=True)
class DryRunResult:
    cache_status: CacheStatus
    records: tuple[dict[str, object], ...]
    png: bytes
    provider_unavailable: bool
    source: str | None
    generated_at: datetime | None
    written_at: datetime | None


class _V2DryRun:
    def __init__(self, directory: Path, fixture_provider: Callable[[datetime], WeatherBundle], city: str):
        self._cache = WeatherCache(directory / "weather", bundle_type=V2WeatherBundle)
        self._provider = fixture_provider
        self._city = city

    def cycle(self, now: datetime) -> DryRunResult:
        if now.utcoffset() is None:
            raise ValueError("The dry-run clock must include a timezone.")
        weather = self._cache.read(now=now, city=self._city)
        failed = False
        if weather.status is not CacheStatus.FRESH:
            try:
                bundle = self._provider(now)
            except DryRunProviderUnavailable:
                failed = True
            else:
                if bundle.city != self._city or bundle.generated_at > now:
                    raise WeatherDataError("A dry-run fixture cannot change the city or come from the future.")
                self._cache.write(bundle)
        weather = self._cache.read(now=now, city=self._city, prefer_complete=True)

        records = recommend_production_window(weather)
        if records:
            image = render_production_v4_screen(weather.bundle, records, status=weather.status)
        else:
            image = render_unavailable_screen(status=weather.status, city=self._city,
                                              last_updated=weather.bundle.generated_at if weather.bundle else None)
        output = BytesIO()
        image.save(output, format="PNG")
        return DryRunResult(weather.status, records, output.getvalue(), failed, weather.source,
                            weather.bundle.generated_at if weather.bundle else None, weather.written_at)


@contextmanager
def isolated_v2_dry_run(
    fixture_provider: Callable[[datetime], WeatherBundle], *, city: str = "杭州",
) -> Iterator[_V2DryRun]:
    """Give one fixture-only runtime a private, short-lived weather cache."""
    with TemporaryDirectory(prefix="yihou-v2-dry-run-") as directory:
        yield _V2DryRun(Path(directory), fixture_provider, city)
