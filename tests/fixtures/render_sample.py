"""Synthetic Hangzhou weather for layout comparison, without a local cache or API."""

import argparse
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from fixtures.weather import ZONE, forecast_payload, history_payload
from yihou_weather.cache import CachedWeather, CacheStatus
from yihou_weather.models import Attribution, WeatherBundle, window_dates
from yihou_weather.outfit import OutfitBundle, recommend_outfits
from yihou_weather.qweather import _forecasts, _historical_day
from yihou_weather.render import (
    render_cached_v2_screen, render_unavailable_screen, render_weather, render_weather_screen,
)


def weather_sample() -> WeatherBundle:
    now = datetime(2026, 12, 1, 7, 30, tzinfo=ZONE)
    dates = window_dates(now.date())
    histories = []
    for index, day in enumerate(dates[:2]):
        response = history_payload(day)
        response["weatherDaily"].update(tempMax=("18", "20")[index], tempMin=("8", "10")[index])
        if index == 0:
            for hour in response["weatherHourly"]:
                hour.update(text="多云", icon="101")
        histories.append(_historical_day(response, day, now, ZONE))

    response = forecast_payload(now.date())
    for row, (hi, lo, code, condition) in zip(
        response["days"], ((24, 13, "101", "多云"), (21, 16, "305", "小雨"),
                            (17, 9, "104", "阴"), (15, 6, "100", "晴")), strict=True,
    ):
        row["temperatureMax"]["value"] = hi
        row["temperatureMin"]["value"] = lo
        row["daytime"]["condition"] = {"text": condition, "code": code}
        row["daytime"]["precipitation"]["probability"] = 0.1
    rainy = response["days"][1]["daytime"]["precipitation"]
    rainy["probability"] = 0.65
    rainy["amount"]["value"] = 0.2
    windy = response["days"][2]["daytime"]
    windy["wind"]["speed"]["value"] = 7.2
    windy["wind"]["scale"] = 4
    windy["windGustMax"]["value"] = 11
    forecast, attributions, tag = _forecasts(response, dates[2:], now, ZONE)
    return WeatherBundle("杭州", ZONE.key, now.date(), now, tuple(histories) + forecast,
                         Attribution(("QWeather",), ("Synthetic license",), attributions, tag))


def preview_sample() -> tuple[WeatherBundle, OutfitBundle]:
    bundle = weather_sample()
    return bundle, recommend_outfits(CachedWeather(CacheStatus.FRESH, bundle))


def final_previews(weather: WeatherBundle, outfits: OutfitBundle):
    for name, state in (
        ("a-plus", CacheStatus.FRESH), ("fresh", CacheStatus.FRESH),
        ("delayed", CacheStatus.DELAYED), ("expired", CacheStatus.EXPIRED),
    ):
        yield f"yihou-weather-{name}.png", render_weather_screen(
            weather, outfits, status=state, current_date=weather.window_anchor_date, synthetic=True,
        )
    yield "yihou-weather-unavailable.png", render_unavailable_screen(
        current_date=weather.window_anchor_date, synthetic=True,
    )


def v2_sample_recommendations(today: str) -> Callable[[CachedWeather], list[dict]]:
    """Return a synthetic provider bound to the weather snapshot it receives."""
    fixtures = json.loads(Path(__file__).with_name("recommendation_contract_valid.json").read_text())

    def recommend(weather: CachedWeather) -> list[dict]:
        assert weather.bundle is not None
        keys = ("history_not_applicable", "history_not_applicable", today,
                "three", "future_unavailable", "two")
        return [
            fixtures[key] | {"date": day.date.isoformat(), "day_role": day.day_role}
            for day, key in zip(weather.bundle.days, keys, strict=True)
        ]

    return recommend


def v2_previews():
    bundle = weather_sample()
    for label, status, today in (
        ("five", CacheStatus.FRESH, "five"),
        ("six", CacheStatus.FRESH, "six"),
        ("no-outfit", CacheStatus.DELAYED, "future_unavailable"),
        ("cache-expired", CacheStatus.EXPIRED, "six"),
    ):
        yield f"yihou-v2-{label}.png", render_cached_v2_screen(
            CachedWeather(status, bundle), v2_sample_recommendations(today),
            current_date=bundle.window_anchor_date, synthetic=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--final", action="store_true", help="Write A+ and its cache-state previews.")
    mode.add_argument("--v2", action="store_true", help="Write V2 previews using synthetic contract results.")
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    if args.v2:
        for name, image in v2_previews():
            image.save(output / name, format="PNG")
        return
    weather, outfits = preview_sample()
    if args.final:
        for name, image in final_previews(weather, outfits):
            image.save(output / name, format="PNG")
        return
    for layout in ("a", "b"):
        render_weather(weather, outfits, layout=layout, synthetic=True).save(
            output / f"layout-{layout}.png", format="PNG",
        )


if __name__ == "__main__":
    main()
