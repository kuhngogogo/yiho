import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fixtures.render_sample import weather_sample
from test_production_f1 import forecast_day
from test_qweather import forecast_payload
from yihou_weather.cache import CachedWeather, CacheStatus, WeatherCache
from yihou_weather.models import Condition, V2WeatherBundle, WeatherBundle, WeatherDataError
from yihou_weather.outfit_composer import recommend_production_window
from yihou_weather.qweather import _forecasts


class V2BusinessTest(unittest.TestCase):
    def setUp(self):
        self.sample = weather_sample()
        self.at = self.sample.generated_at
        self.dates = tuple(day.date for day in self.sample.days[2:])
        self.payload = forecast_payload(self.dates[0])
        self.zone = ZoneInfo(self.sample.timezone)

    def parse(self, *, allow_partial):
        return _forecasts(self.payload, self.dates, self.at, self.zone, allow_partial=allow_partial)[0]

    def window(self, forecasts):
        return V2WeatherBundle(self.sample.city, self.sample.timezone, self.dates[0], self.at,
                               self.sample.days[:2] + forecasts, self.sample.attribution)

    def test_missing_temperature_preserves_provider_wind_and_legacy_stays_strict(self):
        row = self.payload["days"][0]
        row.pop("temperatureMax")
        row["daytime"]["wind"]["speed"] = {"unit": "m/s", "value": 6}
        with self.assertRaises(WeatherDataError):
            self.parse(allow_partial=False)
        bundle = self.window(self.parse(allow_partial=True))
        self.assertIsNone(bundle.days[2].temp_max_c)
        with self.assertRaises(WeatherDataError):
            WeatherBundle.from_json(bundle.to_json())

        with tempfile.TemporaryDirectory() as directory:
            cache = WeatherCache(Path(directory) / "v2", bundle_type=V2WeatherBundle)
            cache.write(bundle)
            weather = cache.read(now=self.at + timedelta(hours=4))
            self.assertEqual(weather.status, CacheStatus.DELAYED)
            records = recommend_production_window(weather)
        self.assertEqual([entry["availability"] for entry in records[:3]],
                         ["not_applicable", "not_applicable", "unavailable"])
        today = records[2]
        self.assertIsNone(today["thermal_level"])
        self.assertIsNone(today["outfit"])
        self.assertEqual(today["weather_needs"]["wind_protection"], "required")
        self.assertEqual(today["reasons"], ["wind"])

    def test_invalid_temperature_is_not_relabelled_as_missing(self):
        self.payload["days"][0]["temperatureMin"] = {"unit": "°F", "value": 34}
        with self.assertRaises(WeatherDataError):
            self.parse(allow_partial=True)

    def test_precipitation_type_round_trip_and_absence(self):
        period = self.payload["days"][0]["daytime"]
        period["precipitation"]["type"] = "rain"
        bundle = V2WeatherBundle.from_json(self.window(self.parse(allow_partial=True)).to_json())
        self.assertEqual(bundle.days[2].forecast_detail.daytime.precipitation_type, "rain")
        del period["precipitation"]["type"]
        self.assertIsNone(self.parse(allow_partial=True)[0].forecast_detail.daytime.precipitation_type)

    def test_v2_optional_code_and_phase_do_not_change_legacy_input_or_cache(self):
        period = self.payload["days"][0]["daytime"]
        period["precipitation"]["type"] = False
        legacy = self.parse(allow_partial=False)[0]
        self.assertIsNone(legacy.forecast_detail.daytime.precipitation_type)
        del period["precipitation"]["type"]
        del period["condition"]["code"]
        self.assertIsNone(self.parse(allow_partial=True)[0].forecast_detail.daytime.condition.code)
        with self.assertRaises(WeatherDataError):
            self.parse(allow_partial=False)
        self.assertNotIn('"precipitation_type"', self.sample.to_json())

    def test_new_precipitation_fields_reject_malformed_measurements(self):
        for field, value in (("type", False), ("type", " "), ("probability", "NaN"),
                             ("probability", 40), ("amount", {"unit": "cm", "value": 0.1})):
            self.payload = forecast_payload(self.dates[0])
            self.payload["days"][0]["daytime"]["precipitation"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(WeatherDataError):
                self.parse(allow_partial=True)

    def test_quality_requires_specific_evidence_and_daily_effect(self):
        today = forecast_day(daytime={"wind_gust_ms": None, "precip_mm": 0.2})
        bundle = self.window((today,) + self.sample.days[3:])
        record = recommend_production_window(CachedWeather(CacheStatus.FRESH, bundle))[2]
        self.assertEqual(record["data_quality_notes"], [
            {"code": "observation_missing", "signal": "gust"},
            {"code": "evidence_conflict", "signal": "precipitation"},
        ])
        today = forecast_day(daytime={"wind_gust_ms": None, "precip_mm": 0.2},
                             nighttime={"wind_speed_ms": 6, "condition": Condition("小雨")})
        bundle = self.window((today,) + self.sample.days[3:])
        self.assertEqual(recommend_production_window(CachedWeather(CacheStatus.DELAYED, bundle))[2]
                         ["data_quality_notes"], [])

    def test_unknown_context_is_not_missing_or_conflicting_observation(self):
        today = forecast_day(daytime={"condition": Condition("雨夹雪"), "precip_mm": 0.2})
        bundle = self.window((today,) + self.sample.days[3:])
        result = recommend_production_window(CachedWeather(CacheStatus.FRESH, bundle))[2]
        self.assertEqual(result["weather_needs"]["rain_protection"], "unknown")
        self.assertEqual(result["availability"], "available")
        self.assertEqual(result["data_quality_notes"], [])
