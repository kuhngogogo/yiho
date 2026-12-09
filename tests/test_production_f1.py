import unittest
from dataclasses import replace

from fixtures.render_sample import weather_sample
from yihou_weather.models import Condition
from yihou_weather.requirement_engine import Need, PRODUCTION_RULES, evaluate_production_day, weather_reason_codes


def forecast_day(*, daytime=None, nighttime=None, **extrema):
    today = weather_sample().days[2]
    detail = today.forecast_detail
    clear = {"condition": Condition("晴"), "precip_mm": 0, "precip_probability": 0,
             "wind_speed_ms": 0, "wind_gust_ms": 0}
    return replace(today, forecast_detail=replace(
        detail, daytime=replace(detail.daytime, **(clear | (daytime or {}))),
        nighttime=replace(detail.nighttime, **(clear | (nighttime or {}))),
    ), **extrema)


class ProductionF1Test(unittest.TestCase):
    def test_a2_boundaries_and_c08(self):
        for index, (high, low) in enumerate(((30, 22), (25, 17), (20, 10), (13, 4), (6, -2)), 1):
            for temp_max, temp_min, grade in ((high, low, index), (high + 0.01, low + 0.01, index),
                                              (high - 0.01, low, index + 1), (high, low - 0.01, index + 1)):
                day = forecast_day(temp_max_c=temp_max, temp_min_c=temp_min)
                result = evaluate_production_day(day)
                self.assertEqual((result.date, result.temp_max_c, result.temp_min_c), (day.date, temp_max, temp_min))
                self.assertIs(result.daytime.weather, day.forecast_detail.daytime)
                self.assertEqual(result.thermal_level, f"T{grade}")
                self.assertNotIn("temp_max_c", result.contract_fields())

    def test_exact_temperature_range(self):
        for high, low, expected in ((10.1, 0.1, Need.REQUIRED), (9.99, 0, Need.NOT_REQUIRED),
                                    (10.01, 0, Need.REQUIRED), (10, 1e-20, Need.NOT_REQUIRED)):
            result = evaluate_production_day(forecast_day(temp_max_c=high, temp_min_c=low))
            self.assertEqual(result.temperature_range, expected)

    def test_ordinary_wind_thresholds_and_missing(self):
        for field, threshold, code in (("wind_speed_ms", 6, "wind"), ("wind_gust_ms", 9, "gust")):
            for value, expected in ((threshold - 0.01, Need.NOT_REQUIRED), (threshold, Need.REQUIRED),
                                    (threshold + 0.01, Need.REQUIRED), (None, Need.UNKNOWN)):
                result = evaluate_production_day(forecast_day(nighttime={field: value}))
                self.assertEqual(result.wind_protection, expected)
                self.assertEqual(code in weather_reason_codes(result), expected == Need.REQUIRED)

    def test_extreme_cold_and_special_wind(self):
        for field, threshold in (("wind_speed_ms", 10), ("wind_gust_ms", 15)):
            for value, expected in ((threshold - 0.01, False), (threshold, True),
                                    (threshold + 0.01, True), (None, False)):
                result = evaluate_production_day(forecast_day(temp_max_c=2, temp_min_c=-5, nighttime={field: value}))
                self.assertEqual(result.special_layering_allowed, expected)
        for high, low, expected in ((1.99, -5.01, True), (2.01, -5, False), (2, -4.99, False)):
            result = evaluate_production_day(forecast_day(temp_max_c=high, temp_min_c=low,
                                                          nighttime={"wind_speed_ms": 10}))
            self.assertEqual(result.special_layering_allowed, expected)

    def test_rain_numeric_thresholds_and_context(self):
        rain = Condition("小雨")
        for value, expected in ((0.39, False), (0.4, True), (0.41, True)):
            self.assertIs(PRODUCTION_RULES.rain_probability(value, rain), expected)
        for value, expected in ((0.09, False), (0.1, False), (0.11, True)):
            self.assertIs(PRODUCTION_RULES.rain_amount(value, rain), expected)
        for options, expected in (
            ({"condition": rain, "precip_probability": None, "precip_mm": 0}, Need.REQUIRED),
            ({"condition": Condition("小雪"), "precip_mm": 2}, Need.UNKNOWN),
            ({"condition": Condition("雨夹雪"), "precip_probability": 0.9}, Need.UNKNOWN),
            ({"condition": Condition("少云"), "precip_mm": 0.11}, Need.UNKNOWN),
            ({"condition": Condition("晴"), "precip_mm": 0.1}, Need.NOT_REQUIRED),
        ):
            result = evaluate_production_day(forecast_day(daytime=options))
            self.assertEqual(result.rain_protection, expected)

    def test_daily_positive_overrides_other_period_conflict(self):
        result = evaluate_production_day(forecast_day(
            daytime={"precip_mm": 0.11, "wind_speed_ms": None},
            nighttime={"condition": Condition("小雨"), "wind_gust_ms": 9},
        ))
        self.assertEqual(result.rain_protection, Need.REQUIRED)
        self.assertEqual(result.wind_protection, Need.REQUIRED)
        self.assertEqual(weather_reason_codes(result), ["temperature", "gust", "precipitation", "temperature_range"])

    def test_provider_precipitation_context_matrix(self):
        from yihou_weather.requirement_engine import weather_quality_notes

        for code, text, kind, probability, amount, expected, quality in (
            ("305", "Rain", None, None, None, "required", None),
            ("399", "雨", "unknown", 0, 0, "required", None),
            ("400", "小雪", "snow", 0.8, 2, "unknown", None),
            ("404", "雨夹雪", "mixed", 0.8, 2, "unknown", None),
            ("313", "冻雨", "ice", 0.8, 2, "unknown", None),
            ("313", "冻雨", "rain", 0.8, 2, "unknown", "evidence_conflict"),
            ("104", "阴", "none", 0, 0, "not_required", None),
            ("104", "阴", "none", 0, 0.11, "unknown", "evidence_conflict"),
            ("104", "阴", "unknown", 0.8, 2, "unknown", None),
            ("104", "阴", None, 0.8, 2, "unknown", None),
            ("104", "阴", "rain", 0.39, 0.1, "not_required", None),
            ("104", "阴", "rain", 0.4, 0.1, "required", None),
            ("104", "阴", "rain", 0.41, 0.1, "required", None),
            ("104", "阴", "rain", 0.39, 0.11, "required", None),
            ("104", "阴", "rain", None, 0.1, "unknown", "observation_missing"),
            ("100", "晴", "rain", 0.4, 0.1, "unknown", "evidence_conflict"),
            ("102", "少云", None, 0, 0.11, "unknown", "evidence_conflict"),
            ("999", "小雨", None, 0.9, 2, "unknown", None),
            ("305", "小雪", None, 0.9, 2, "unknown", "evidence_conflict"),
        ):
            with self.subTest(code=code, kind=kind, probability=probability, amount=amount):
                evidence = {"condition": Condition(text, code), "precipitation_type": kind,
                            "precip_probability": probability, "precip_mm": amount}
                for side in ("daytime", "nighttime"):
                    needs = evaluate_production_day(forecast_day(**{side: evidence}))
                    self.assertEqual(needs.rain_protection.value, expected)
                    self.assertEqual(weather_quality_notes(needs), [] if quality is None else [
                        {"code": quality, "signal": "precipitation"},
                    ])
