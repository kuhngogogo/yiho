import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

from fixtures.weather import city_payload, forecast_payload, history_payload
from test_qweather import CONFIG, response
from yihou_weather.cache import PRIMARY, CacheStatus, WeatherCache
from yihou_weather.models import WeatherBundle, window_dates
from yihou_weather.outfit import outfits_to_json, recommend_outfits
from yihou_weather.service import RefreshFailure, refresh_weather

START = datetime(2026, 12, 31, 0, tzinfo=UTC)


class BusinessPipelineTest(unittest.TestCase):
    def setUp(self):
        self.cache = WeatherCache(Path(self.enterContext(tempfile.TemporaryDirectory())) / "cache")
        self.network = self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError))
        self.enterContext(patch("yihou_weather.qweather.create_token", return_value="SyntheticPipelineAuth"))
        make_session = self.enterContext(patch("yihou_weather.qweather.requests.Session"))
        self.session = make_session.return_value.__enter__.return_value
        self.addCleanup(self.network.assert_not_called)

    def initial_responses(self):
        anchor = START.date()  # 00:00 UTC is 08:00 on the same date in Shanghai.
        return [city_payload(), history_payload(anchor - timedelta(days=2)),
                history_payload(anchor - timedelta(days=1)), forecast_payload(anchor)]

    def test_fetch_publish_read_advise_then_fallback_expiry_and_midnight(self):
        original = self.initial_responses()
        self.session.get.side_effect = [response(item) for item in original] + [
            requests.exceptions.Timeout("SyntheticPipelineAuth"),
        ]
        result = refresh_weather(CONFIG, self.cache, clock=lambda: START)
        self.assertIsNone(result.failure)
        self.assertEqual(result.weather.status, CacheStatus.FRESH)
        self.assertEqual(self.session.get.call_count, 4)

        path = self.cache.directory / PRIMARY
        cached_bytes = path.read_bytes()
        self.assertNotIn(b"SyntheticPipelineAuth", cached_bytes)
        self.assertNotIn(b"999000001", cached_bytes)
        self.assertNotIn(b"12.34567", cached_bytes)
        cached = self.cache.read(now=START, city="杭州")
        self.assertEqual(WeatherBundle.from_json(cached_bytes.decode()), cached.bundle)
        self.assertEqual(cached.bundle, result.weather.bundle)
        self.assertEqual(tuple(day.date for day in cached.bundle.days), window_dates(START.date()))
        self.assertEqual(cached.bundle.attribution.history_sources, ("QWeather",))
        self.assertEqual(cached.bundle.attribution.history_licenses, ("Synthetic license",))
        self.assertEqual(cached.bundle.attribution.forecast_attributions, ("https://example.invalid/weather",))

        advice = recommend_outfits(cached)
        self.assertEqual([item.date for item in advice], [day.date for day in cached.bundle.days])
        self.assertTrue(all(day.outfit_advice is None for day in advice[:2]))
        self.assertTrue(all(day.outfit_advice.rain_gear == "雨伞" for day in advice[2:]))
        self.assertEqual(len(json.loads(outfits_to_json(advice))), 6)

        delayed = START + timedelta(hours=4)
        with self.assertNoLogs():
            failure = refresh_weather(CONFIG, self.cache, clock=lambda: delayed)
        self.assertEqual(failure.failure, RefreshFailure.NETWORK)
        self.assertEqual(failure.weather.status, CacheStatus.DELAYED)
        self.assertEqual(failure.weather.bundle.generated_at, START)
        self.assertEqual(recommend_outfits(failure.weather), advice)
        self.assertEqual(path.read_bytes(), cached_bytes)
        self.assertEqual(self.session.get.call_count, 5)

        for check, status in (
            (START + timedelta(hours=12, seconds=1), CacheStatus.EXPIRED),
            (START + timedelta(hours=16), CacheStatus.WINDOW_STALE),
        ):
            with self.subTest(status=status):
                state = self.cache.read(now=check, city="杭州")
                self.assertEqual(state.status, status)
                self.assertTrue(all(item.outfit_advice is None for item in recommend_outfits(state)))

    def test_partial_forecast_stays_nullable_through_cache_and_rule_engine(self):
        payloads = self.initial_responses()
        forecast = payloads[-1]["days"][0]
        forecast["daytime"]["precipitation"].pop("probability")
        forecast["daytime"]["precipitation"]["amount"]["value"] = 0.2
        for part in (forecast["daytime"], forecast["nighttime"]):
            part["wind"].pop("speed")
        self.session.get.side_effect = [response(item) for item in payloads]
        result = refresh_weather(CONFIG, self.cache, clock=lambda: START)
        self.assertIsNone(result.failure)
        weather = self.cache.read(now=START)
        period = weather.bundle.days[2].forecast_detail.daytime
        self.assertIsNone(period.precip_probability)
        self.assertIsNone(period.wind_speed_ms)
        outfit = recommend_outfits(weather)[2].outfit_advice
        self.assertEqual(outfit.rain_gear, "雨伞")
        self.assertIsNone(outfit.wind_protection)
        self.assertTrue(any("持续风速缺失" in line for line in outfit.data_quality_notes))
