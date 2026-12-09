"""Offline F1 coverage. All numeric rules and condition codes below are synthetic."""

import itertools
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fixtures.render_sample import weather_sample
from yihou_weather.cache import CachedWeather, CacheStatus, WeatherCache
from yihou_weather.models import Condition, WeatherDataError
from yihou_weather.recommendation_contract import validate_recommendation_window
from yihou_weather.requirement_engine import (
    Need, RainCondition, RequirementRules, evaluate_day, evaluate_requirements,
)

from test_recommendation_contract import Draft202012Validator, FormatChecker, SCHEMA, VALID


def classify_condition(period):
    return {
        "test-rain": RainCondition.RAIN,
        "test-snow": RainCondition.SNOW,
        "test-dry": RainCondition.NO_RAIN,
        "test-conflict": RainCondition.CONFLICT,
    }.get(period.condition.code, RainCondition.UNKNOWN)


def negative_coverage(_period, signals):
    return all(signal is Need.NOT_REQUIRED for signal in signals)


RULES = RequirementRules(
    temperature_range=lambda delta: delta >= 8,
    sustained_wind=lambda value: value >= 5,
    gust=lambda value: value >= 10,
    rain_probability=lambda value, condition: None if condition.code == "test-snow" else value >= 0.6,
    rain_amount=lambda value, condition: None if condition.code == "test-snow" else value > 2,
    rain_condition=classify_condition,
    wind_negative_coverage=negative_coverage,
    rain_negative_coverage=negative_coverage,
)


class RequirementEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = weather_sample()
        cls.today = cls.bundle.days[2]

    def day(self, *, daytime=None, nighttime=None, **temperature):
        detail = self.today.forecast_detail
        blank = dict(wind_speed_ms=0, wind_gust_ms=0, precip_probability=0, precip_mm=0,
                     condition=Condition("合成干燥", "test-dry"))
        return replace(self.today, forecast_detail=replace(
            detail, daytime=replace(detail.daytime, **(blank | (daytime or {}))),
            nighttime=replace(detail.nighttime, **(blank | (nighttime or {}))),
        ), **temperature)

    def test_no_calibration_does_not_infer_a_grade_or_protection(self):
        result = evaluate_day(self.day(daytime={"wind_speed_ms": 30, "precip_mm": 20}))
        self.assertIsNone(result.thermal_level)
        self.assertEqual(result.delta_c, 11)
        self.assertEqual((result.temperature_range, result.wind_protection, result.rain_protection),
                         (Need.UNKNOWN,) * 3)
        self.assertFalse(result.special_layering_allowed)

    def test_thermal_rule_receives_both_extrema_and_preserves_all_six_grades(self):
        pairs = {(30, 25): "T1", (30, 20): "T2", (22, 20): "T3",
                 (22, 10): "T4", (10, 3): "T5", (10, -2): "T6"}
        rules = replace(RULES, thermal_level=lambda high, low: pairs.get((high, low)))
        for (high, low), expected in pairs.items():
            with self.subTest(high=high, low=low):
                day = self.day(temp_max_c=high, temp_min_c=low)
                self.assertEqual(evaluate_day(day, rules).thermal_level, expected)
                changed = replace(rules, temperature_range=lambda _: None)
                self.assertEqual(evaluate_day(day, changed).thermal_level, expected)
        self.assertIsNone(evaluate_day(self.day(), rules).thermal_level)

    def test_delta_boundary_and_invalid_temperatures(self):
        for delta, expected in ((0, Need.NOT_REQUIRED), (7.9, Need.NOT_REQUIRED),
                                (8, Need.REQUIRED), (8.1, Need.REQUIRED)):
            with self.subTest(delta=delta):
                result = evaluate_day(self.day(temp_max_c=delta, temp_min_c=0), RULES)
                self.assertEqual((result.delta_c, result.temperature_range), (delta, expected))
        for high, low in ((None, 0), (2, None), (None, None), (-1, 0), (float("inf"), 0)):
            with self.subTest(high=high, low=low), self.assertRaises(WeatherDataError):
                self.day(temp_max_c=high, temp_min_c=low)

    def test_independent_wind_signals_and_missing_values(self):
        for sustained, gust, expected in (
            (4.9, 9.9, Need.NOT_REQUIRED), (5, None, Need.REQUIRED), (5.1, None, Need.REQUIRED),
            (None, 10, Need.REQUIRED), (None, 10.1, Need.REQUIRED), (5, 10, Need.REQUIRED),
            (0, None, Need.UNKNOWN), (None, 0, Need.UNKNOWN), (None, None, Need.UNKNOWN),
        ):
            with self.subTest(sustained=sustained, gust=gust):
                result = evaluate_day(self.day(daytime={"wind_speed_ms": sustained, "wind_gust_ms": gust}), RULES)
                self.assertEqual(result.daytime.wind_protection, expected)
                self.assertEqual(result.wind_protection, expected)
                self.assertEqual(result.daytime.weather.wind_speed_ms, sustained)
                if sustained == 0:
                    self.assertEqual(result.daytime.sustained_wind, Need.NOT_REQUIRED)
                if sustained is None:
                    self.assertEqual(result.daytime.sustained_wind, Need.UNKNOWN)

    def test_rain_independent_numeric_boundaries_and_condition_evidence(self):
        for probability, amount, code, expected in (
            (0.59, 1.9, "test-dry", Need.NOT_REQUIRED),
            (0.59, 2, "test-dry", Need.NOT_REQUIRED),
            (0.59, 2.1, "test-dry", Need.REQUIRED),
            (0.6, None, "test-dry", Need.REQUIRED),
            (0.61, 0, "test-dry", Need.REQUIRED),
            (0.6, 2.1, "test-dry", Need.REQUIRED),
            (None, 2.1, "test-dry", Need.REQUIRED),
            (None, 0, "test-dry", Need.UNKNOWN),
            (None, None, "test-dry", Need.UNKNOWN),
            (None, None, "test-rain", Need.REQUIRED),
            (0, 0, "test-rain", Need.REQUIRED),
            (1, 3, "test-snow", Need.UNKNOWN),
            (1, 3, "test-conflict", Need.UNKNOWN),
            (0, 0, "test-unmapped-mixed-phase", Need.UNKNOWN),
        ):
            with self.subTest(probability=probability, amount=amount, code=code):
                result = evaluate_day(self.day(daytime={
                    "precip_probability": probability, "precip_mm": amount,
                    "condition": Condition("合成天气", code),
                }), RULES)
                self.assertEqual(result.daytime.rain_protection, expected)
                self.assertEqual(result.rain_protection, expected)
                self.assertEqual(result.daytime.weather.condition.code, code)

    def test_plain_snow_does_not_trigger_but_separately_confirmed_rain_can(self):
        snow = {"condition": Condition("合成纯雪", "test-snow"), "precip_probability": 1, "precip_mm": 3}
        result = evaluate_day(self.day(daytime=snow), RULES)
        self.assertEqual(result.daytime.rain_condition, RainCondition.SNOW)
        self.assertEqual(result.rain_protection, Need.UNKNOWN)
        result = evaluate_day(self.day(daytime=snow, nighttime={
            "condition": Condition("合成夜雨", "test-rain"),
        }), RULES)
        self.assertEqual(result.rain_protection, Need.REQUIRED)

    def test_negative_evidence_requires_coverage_approval(self):
        result = evaluate_day(self.day(), replace(RULES, wind_negative_coverage=None,
                                                  rain_negative_coverage=None))
        self.assertEqual((result.wind_protection, result.rain_protection), (Need.UNKNOWN, Need.UNKNOWN))

    def test_all_nine_day_night_combinations_for_both_channels(self):
        periods = {
            Need.REQUIRED: dict(wind_speed_ms=5, precip_probability=0.6),
            Need.NOT_REQUIRED: {},
            Need.UNKNOWN: dict(wind_speed_ms=None, precip_probability=None),
        }
        expected = (
            (Need.REQUIRED, Need.REQUIRED, Need.REQUIRED),
            (Need.REQUIRED, Need.NOT_REQUIRED, Need.UNKNOWN),
            (Need.REQUIRED, Need.UNKNOWN, Need.UNKNOWN),
        )
        for (i, daytime), (j, nighttime) in itertools.product(enumerate(periods), repeat=2):
            with self.subTest(daytime=daytime, nighttime=nighttime):
                result = evaluate_day(self.day(daytime=periods[daytime], nighttime=periods[nighttime]), RULES)
                for field in ("wind_protection", "rain_protection"):
                    self.assertEqual(getattr(result.daytime, field), daytime)
                    self.assertEqual(getattr(result.nighttime, field), nighttime)
                    self.assertEqual(getattr(result, field), expected[i][j])

    def test_wind_and_rain_remain_independent_across_periods(self):
        result = evaluate_day(self.day(daytime={"wind_speed_ms": None, "wind_gust_ms": 10},
                                       nighttime={"precip_probability": 0.6}), RULES)
        self.assertEqual(result.daytime.rain_protection, Need.NOT_REQUIRED)
        self.assertEqual(result.nighttime.wind_protection, Need.NOT_REQUIRED)
        self.assertEqual((result.wind_protection, result.rain_protection), (Need.REQUIRED,) * 2)

    def test_special_layering_requires_both_separate_positive_findings(self):
        day = self.day(daytime={"wind_speed_ms": 5})
        for cold, strong in itertools.product((True, False, None), repeat=2):
            with self.subTest(cold=cold, strong=strong):
                rules = replace(RULES, thermal_level=lambda *_: "T6", extreme_cold=lambda *_: cold,
                                strong_wind=lambda _: strong)
                result = evaluate_day(day, rules)
                self.assertEqual(result.wind_protection, Need.REQUIRED)
                self.assertEqual(result.special_layering_allowed, cold is True and strong is True)

    def test_special_layering_uses_injected_cold_and_strong_wind_boundaries(self):
        def strong_wind(forecast):
            gust = forecast.nighttime.wind_gust_ms
            return gust >= 15 if gust is not None else None

        rules = replace(RULES, extreme_cold=lambda high, low: high <= 0 and low <= -8,
                        strong_wind=strong_wind)
        for high, low, gust, allowed in (
            (0, -8, 15, True), (0.1, -8, 15, False),
            (0, -7.9, 15, False), (0, -8, 14.9, False),
            (-1, -9, None, False),
        ):
            with self.subTest(high=high, low=low, gust=gust):
                day = self.day(temp_max_c=high, temp_min_c=low, nighttime={"wind_gust_ms": gust})
                self.assertEqual(evaluate_day(day, rules).special_layering_allowed, allowed)

    def test_cached_snapshot_round_trip_preserves_requirements(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = WeatherCache(Path(directory))
            cache.write(self.bundle)
            cached = cache.read(now=self.bundle.generated_at, city=self.bundle.city)
            self.assertEqual(cached.status, CacheStatus.FRESH)
            self.assertEqual(evaluate_requirements(cached, RULES),
                             evaluate_requirements(CachedWeather(CacheStatus.FRESH, self.bundle), RULES))

    def test_history_is_not_evaluated_and_unusable_window_is_skipped(self):
        def unexpected(*_):
            self.fail("Rule called for history or unusable weather")

        rules = replace(RULES, thermal_level=unexpected, wind_negative_coverage=unexpected)
        result = evaluate_day(self.bundle.days[0], rules)
        self.assertIsNone(result.daytime)
        self.assertIsNone(result.contract_fields()["weather_needs"])
        for status in (CacheStatus.UNAVAILABLE, CacheStatus.EXPIRED,
                       CacheStatus.WINDOW_STALE, CacheStatus.CLOCK_INVALID):
            with self.subTest(status=status):
                self.assertEqual(evaluate_requirements(CachedWeather(status, self.bundle), rules), ())
        self.assertEqual(evaluate_requirements(CachedWeather(CacheStatus.FRESH), rules), ())

    @unittest.skipUnless(Draft202012Validator, "Draft 2020-12 validator unavailable in this interpreter")
    def test_v3_weather_projection_combines_with_existing_contract_fixtures(self):
        rules = replace(RULES, thermal_level=lambda *_: "T4")
        validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
        for status in (CacheStatus.FRESH, CacheStatus.DELAYED):
            with self.subTest(status=status):
                requirements = evaluate_requirements(CachedWeather(status, self.bundle), rules)
                self.assertEqual(len(requirements), 6)
                keys = ("history_not_applicable", "history_not_applicable",
                        "two", "six_layered_bottom", "future_unavailable", "two")
                records = []
                for key, result in zip(keys, requirements, strict=True):
                    record = VALID[key] | result.contract_fields()
                    validator.validate(record)
                    records.append(record)
                validate_recommendation_window(self.bundle.days, records)
                self.assertEqual(records[2]["schema_version"], 3)
                self.assertEqual(records[2]["thermal_level"], "T4")
                self.assertEqual(records[2]["weather_needs"], {
                    "wind_protection": requirements[2].wind_protection.value,
                    "rain_protection": requirements[2].rain_protection.value,
                })
