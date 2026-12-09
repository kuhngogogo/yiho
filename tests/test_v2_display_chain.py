import io
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from struct import unpack_from
from unittest.mock import Mock, patch

from fixtures.render_sample import v2_sample_recommendations, weather_sample
from test_outfit_composer import GRADES, RULES, sample_weather, select_test_choices
from test_recommendation_contract import Draft202012Validator, FormatChecker, SCHEMA
from yihou_weather.outfit_composer import recommend_v2
from yihou_weather.recommendation_contract import display_garment_ids
from yihou_weather.cache import CachedWeather, CacheStatus, WeatherCache
from yihou_weather.render import render_cached_v2_screen, render_unavailable_screen, render_weather_screen


class V2DisplayChainTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = weather_sample()

    def test_render_from_on_disk_cache_and_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = WeatherCache(Path(directory) / "weather")
            cache.write(self.bundle)
            for elapsed, layout, expected in (
                (0, "five", CacheStatus.FRESH),
                (4, "six", CacheStatus.DELAYED),
                (0, "six_layered_bottom", CacheStatus.FRESH),
                (4, "future_unavailable", CacheStatus.DELAYED),
            ):
                with self.subTest(layout=layout, status=expected):
                    weather = cache.read(now=self.bundle.generated_at + timedelta(hours=elapsed))
                    self.assertEqual(weather.status, expected)
                    provider = Mock(wraps=v2_sample_recommendations(layout))
                    with patch("requests.sessions.Session.send", side_effect=AssertionError("network")), \
                         patch("yihou_weather.outfit.recommend_outfits", side_effect=AssertionError("V1 rules")):
                        image = render_cached_v2_screen(weather, provider, current_date=self.bundle.window_anchor_date)
                    provider.assert_called_once()
                    self.assertIs(provider.call_args.args[0], weather)
                    expected_page = render_weather_screen(
                        weather.bundle, status=expected, recommendation=v2_sample_recommendations(layout)(weather)[2],
                    )
                    self.assertEqual(image.tobytes(), expected_page.tobytes())
                    stream = io.BytesIO()
                    image.save(stream, "PNG")
                    self.assertEqual(unpack_from(">IIBB", stream.getvalue(), 16), (400, 300, 1, 0))

    @unittest.skipUnless(Draft202012Validator, "Draft 2020-12 validator unavailable")
    def test_cache_composer_contract_assets_and_weather_notice(self):
        synthetic = sample_weather("T6", wind=18, rain=0.8, bundle=self.bundle).bundle
        today = synthetic.days[2]
        today = replace(today, condition=replace(today.condition, text="风雨交加持续至晚间" * 5))
        forecasts = (today, *(
            replace(day, temp_max_c=high, temp_min_c=low)
            for day, (high, low) in zip(synthetic.days[3:], list(GRADES)[:3], strict=True)
        ))
        bundle = replace(synthetic, days=(*synthetic.days[:2], *forecasts))
        validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
        records = []

        def producer(snapshot):
            records.extend(recommend_v2(snapshot, rules=RULES, select=select_test_choices))
            return records

        with tempfile.TemporaryDirectory() as directory:
            cache = WeatherCache(Path(directory) / "weather")
            cache.write(bundle)
            weather = cache.read(now=bundle.generated_at)
            image = render_cached_v2_screen(weather, producer, weather_notice="大风与降雨 · 注意防护")

        self.assertEqual(len(records), 6)
        for record in records:
            validator.validate(record)
        for history in records[:2]:
            self.assertEqual(history["availability"], "not_applicable")
            self.assertIsNone(history["outfit"])
        for forecast in records[2:]:
            self.assertEqual(forecast["availability"], "available")
        self.assertIn("shell_jacket", display_garment_ids(records[2]))
        self.assertIn("umbrella", display_garment_ids(records[2]))
        self.assertIn(0, image.crop((12, 60, 388, 79)).getdata())
        self.assertEqual((image.size, image.mode), ((400, 300), "1"))
        stream = io.BytesIO()
        image.save(stream, "PNG")
        self.assertEqual(unpack_from(">IIBB", stream.getvalue(), 16), (400, 300, 1, 0))

    def test_unusable_weather_uses_status_page_without_producer(self):
        for status in (CacheStatus.EXPIRED, CacheStatus.WINDOW_STALE,
                       CacheStatus.CLOCK_INVALID, CacheStatus.UNAVAILABLE):
            with self.subTest(status=status):
                bundle = None if status == CacheStatus.UNAVAILABLE else self.bundle
                weather = CachedWeather(status, bundle)
                provider = Mock(side_effect=AssertionError("called on unusable cache"))
                image = render_cached_v2_screen(weather, provider)
                provider.assert_not_called()
                expected = render_unavailable_screen(
                    status=status, city="杭州", last_updated=bundle.generated_at if bundle else None,
                )
                self.assertEqual(image.tobytes(), expected.tobytes())

    def test_mismatched_current_date_does_not_call_producer(self):
        provider = Mock()
        with self.assertRaisesRegex(ValueError, "current screen date"):
            render_cached_v2_screen(
                CachedWeather(CacheStatus.FRESH, self.bundle), provider,
                current_date=self.bundle.window_anchor_date + timedelta(days=1),
            )
        provider.assert_not_called()

    def test_invalid_windows_and_future_outfits_fail_without_asset_lookup(self):
        weather = CachedWeather(CacheStatus.FRESH, self.bundle)
        original = v2_sample_recommendations("six")(weather)
        for case, index, updates, message in (
            ("version string", 2, {"schema_version": "3"}, "schema_version"),
            ("legacy today", 2, {"schema_version": 2}, "schema_version"),
            ("legacy history", 0, {"schema_version": 2}, "schema_version"),
            ("order", 0, {"date": original[1]["date"]}, "date and day_role"),
            ("history role", 1, {"day_role": "today"}, "date and day_role"),
            ("future status", 4, {"availability": "not_applicable"}, "availability"),
            ("future unknown garment", 5, {"outfit": original[5]["outfit"] | {"base": ["shirt"]}}, "Unknown garment_id"),
            ("future illegal slot", 5, {"outfit": original[5]["outfit"] | {"shell": ["down_jacket"]}}, "Invalid garment_id"),
            ("seven across slots", 2, {
                "outfit": original[2]["outfit"] | {"bottom": ["long_johns", "trousers"]},
            }, "2–6"),
        ):
            with self.subTest(case=case):
                records = original.copy()
                records[index] = records[index] | updates
                with patch("yihou_weather.render.garment_resolver") as resolver, \
                     self.assertRaisesRegex(ValueError, message):
                    render_cached_v2_screen(weather, lambda _: records)
                resolver.assert_not_called()
        with self.assertRaisesRegex(ValueError, "each weather day"):
            render_cached_v2_screen(weather, lambda _: original[:-1])
        with self.assertRaisesRegex(RuntimeError, "producer failure"):
            render_cached_v2_screen(weather, Mock(side_effect=RuntimeError("producer failure")))
