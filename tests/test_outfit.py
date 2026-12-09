import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

from fixtures.weather import synthetic_bundle
from yihou_weather.cache import CachedWeather, CacheStatus
from yihou_weather.models import Condition, DailyWeather
from yihou_weather.outfit import RULE_VERSION, _recommend, outfits_to_json, recommend_outfits

NOW = datetime(2026, 11, 30, 0, tzinfo=UTC)


class OutfitRuleTest(unittest.TestCase):
    def setUp(self):
        self.bundle = synthetic_bundle(NOW)
        day = self.bundle.days[2]
        detail = day.forecast_detail
        self.day = replace(day, forecast_detail=replace(
            detail, daytime=replace(detail.daytime, precip_probability=0),
        ))

    def temps(self, high, low):
        return _recommend(replace(self.day, temp_max_c=high, temp_min_c=low))

    def periods(self, *, daytime=None, nighttime=None):
        detail = self.day.forecast_detail
        return _recommend(replace(self.day, forecast_detail=replace(
            detail, daytime=replace(detail.daytime, **(daytime or {})),
            nighttime=replace(detail.nighttime, **(nighttime or {})),
        )))

    def test_upper_body_all_boundaries(self):
        for threshold, expected, below in (
            (28, "透气短袖", "短袖或薄长袖"),
            (24, "短袖或薄长袖", "长袖衬衫或薄卫衣"),
            (18, "长袖衬衫或薄卫衣", "卫衣或针织衫"),
            (12, "卫衣或针织衫", "厚卫衣或毛衣"),
            (8, "厚卫衣或毛衣", "保暖内搭＋厚毛衣"),
        ):
            with self.subTest(threshold=threshold):
                self.assertEqual(self.temps(threshold, 0).upper_body, expected)
                self.assertEqual(self.temps(threshold - 0.01, 0).upper_body, below)

    def test_outerwear_all_boundaries(self):
        for threshold, expected, below in (
            (20, None, "薄外套或开衫"),
            (16, "薄外套或开衫", "夹克或薄外套"),
            (12, "夹克或薄外套", "保暖外套"),
            (8, "保暖外套", "厚外套"),
            (4, "厚外套", "羽绒服或厚棉服"),
        ):
            with self.subTest(threshold=threshold):
                self.assertEqual(self.temps(30, threshold).outerwear, expected)
                self.assertEqual(self.temps(30, threshold - 0.01).outerwear, below)

    def test_lower_body_and_optional_shorts(self):
        for high, low, expected in (
            (28, 18, "普通长裤（也可选短裤）"), (27.99, 18, "普通长裤"),
            (28, 17.99, "长裤"), (21, 10, "长裤"), (21, 9.99, "加绒长裤或保暖裤"),
        ):
            with self.subTest(high=high, low=low):
                self.assertEqual(self.temps(high, low).lower_body, expected)

    def test_independent_temperature_rules_produce_concrete_combo(self):
        advice = self.temps(28.1, 8)
        self.assertEqual((advice.upper_body, advice.outerwear, advice.lower_body),
                         ("透气短袖", "保暖外套", "加绒长裤或保暖裤"))
        self.assertIn("透气短袖＋保暖外套＋加绒长裤或保暖裤", advice.summary)
        self.assertTrue(advice.reasons)

    def test_layering_delta_boundary(self):
        self.assertIsNone(self.temps(21.99, 12).layering_note)
        at = self.temps(22, 12)
        self.assertIn("午间可脱", at.layering_note)
        self.assertIn("夹克", at.layering_note)
        self.assertEqual(self.temps(30, 20).layering_note, "早晚加穿薄外套，午间可脱下外层")

    def test_rain_probability_threshold_with_zero_amount(self):
        self.assertIsNone(self.periods(daytime={"precip_probability": 0.399, "precip_mm": 0}).rain_gear)
        for value in (0.4, 0.5):
            advice = self.periods(nighttime={"precip_probability": value, "precip_mm": 0})
            self.assertEqual(advice.rain_gear, "雨伞")
            self.assertIn(f"夜间降水概率 {value:.0%}", " ".join(advice.reasons))

    def test_rain_amount_is_strictly_greater_than_point_one(self):
        self.assertIsNone(self.periods(daytime={"precip_mm": 0.1}).rain_gear)
        self.assertEqual(self.periods(daytime={"precip_mm": 0.1001}).rain_gear, "雨伞")

    def test_weather_text_triggers_rain_gear(self):
        for text in ("小雨", "雨夹雪", "暴雪", "雷阵雨", "雷暴"):
            with self.subTest(text=text):
                advice = self.periods(nighttime={"condition": Condition(text)})
                self.assertEqual(advice.rain_gear, "雨伞")
                self.assertIn(text, " ".join(advice.reasons))
        self.assertIsNone(self.periods(nighttime={"condition": Condition("无雨")}).rain_gear)

    def test_sustained_wind_and_gust_have_separate_thresholds(self):
        self.assertIsNone(self.periods(daytime={"wind_speed_ms": 5.99, "wind_gust_ms": 8.99}).wind_protection)
        wind = self.periods(daytime={"wind_speed_ms": 6, "wind_gust_ms": 8.99})
        self.assertEqual(wind.wind_protection, "增加防风外套")
        self.assertIn("持续风速", " ".join(wind.reasons))
        self.assertNotIn("阵风最高", " ".join(wind.reasons))
        gust = self.periods(nighttime={"wind_speed_ms": 1, "wind_gust_ms": 9})
        self.assertIn("加强防风", gust.wind_protection)
        self.assertIn("阵风最高 9 m/s", " ".join(gust.reasons))
        self.assertNotIn("持续风速最高", " ".join(gust.reasons))
        self.assertIn("防风款", gust.outerwear)

    def test_missing_probability_uses_remaining_amount_and_condition(self):
        unavailable = self.periods(daytime={"precip_probability": None, "precip_mm": None})
        self.assertIsNone(unavailable.rain_gear)
        self.assertIn("降水概率缺失", " ".join(unavailable.data_quality_notes))
        self.assertIn("降水量缺失", " ".join(unavailable.data_quality_notes))
        positive = self.periods(daytime={"precip_probability": None, "precip_mm": 0.11})
        self.assertEqual(positive.rain_gear, "雨伞")
        text = self.periods(daytime={"precip_probability": None, "precip_mm": None, "condition": Condition("雪")})
        self.assertEqual(text.rain_gear, "雨伞")

    def test_missing_sustained_wind_does_not_invent_wind_advice(self):
        advice = self.periods(daytime={"wind_speed_ms": None, "wind_gust_ms": 9},
                              nighttime={"wind_speed_ms": None})
        self.assertIsNone(advice.wind_protection)
        self.assertIn("持续风速缺失", " ".join(advice.data_quality_notes))
        self.assertNotIn("防风", advice.summary)

    def test_missing_temperatures_and_forecast_are_suppressed(self):
        for field in ("temp_max_c", "temp_min_c", "forecast_detail"):
            with self.subTest(field=field):
                day = Mock(spec=DailyWeather, wraps=self.day)
                setattr(day, field, None)
                self.assertIsNone(_recommend(day))

    def test_six_dates_four_advice_two_history_none(self):
        days = recommend_outfits(CachedWeather(CacheStatus.FRESH, self.bundle, "primary"))
        self.assertEqual([row.date for row in days], [row.date for row in self.bundle.days])
        self.assertEqual(sum(row.outfit_advice is not None for row in days), 4)
        self.assertTrue(all(row.outfit_advice is None for row in days[:2]))
        self.assertTrue(all(row.outfit_advice.date == row.date for row in days[2:]))

    def test_non_usable_cache_never_produces_advice(self):
        for status in (CacheStatus.EXPIRED, CacheStatus.WINDOW_STALE, CacheStatus.CLOCK_INVALID):
            with self.subTest(status=status):
                days = recommend_outfits(CachedWeather(status, self.bundle, "primary"))
                self.assertEqual(len(days), 6)
                self.assertTrue(all(row.outfit_advice is None for row in days))
        self.assertEqual(recommend_outfits(CachedWeather(CacheStatus.UNAVAILABLE)), ())

    def test_advice_json_carries_dates_revision_and_nullable_history(self):
        days = recommend_outfits(CachedWeather(CacheStatus.DELAYED, self.bundle, "previous"))
        data = json.loads(outfits_to_json(days))
        self.assertEqual(data[0], {"date": days[0].date.isoformat(), "outfit_advice": None})
        self.assertEqual(data[2]["date"], data[2]["outfit_advice"]["date"])
        self.assertEqual(data[2]["outfit_advice"]["rule_version"], RULE_VERSION)
        self.assertEqual(data[2]["outfit_advice"]["rain_gear"], "雨伞")
        self.assertTrue(data[2]["outfit_advice"]["reasons"])
