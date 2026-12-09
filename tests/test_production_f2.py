import unittest
from dataclasses import replace
from unittest.mock import patch

from test_production_f1 import forecast_day
from yihou_weather.models import Condition
from yihou_weather.outfit_composer import compose_v4_day
from yihou_weather.recommendation_v4 import validate_v4_day
from yihou_weather.requirement_engine import evaluate_production_day


def needs(high, low, **weather):
    return evaluate_production_day(forecast_day(temp_max_c=high, temp_min_c=low, **weather))


class ProductionF2Test(unittest.TestCase):
    def test_c03_first_release_does_not_add_thermal_underwear(self):
        for high, low in ((6, -8), (-2, -10)):
            result = compose_v4_day(needs(high, low))
            self.assertEqual(result["thermal_level"], "T6")
            self.assertEqual(result["availability"], "available")
            self.assertEqual(result["outfit"]["base"], ["sweatshirt"])
            self.assertEqual(result["outfit"]["mid"], ["down_jacket"])
            self.assertEqual(result["outfit"]["bottom"], ["long_johns", "trousers"])

    def test_grade_choices_and_warm_end_boundary(self):
        for high, low, base, mid, bottom in (
            (30, 22, "tshirt_short", [], ["shorts"]),
            (25, 17, "tshirt_short", [], ["trousers"]),
            (24, 14, "tshirt_long", [], ["trousers"]),
            (19, 10, "sweatshirt", [], ["trousers"]),
            (19.99, 9, "sweatshirt", ["fleece"], ["trousers"]),
            (20, 9, "tshirt_long", ["fleece"], ["trousers"]),
            (19.99, 0, "sweatshirt", ["fleece"], ["trousers"]),
            (20, 0, "tshirt_long", ["fleece"], ["trousers"]),
            (19.99, -3, "sweatshirt", ["down_jacket"], ["trousers"]),
            (20, -3, "tshirt_long", ["down_jacket"], ["trousers"]),
        ):
            with self.subTest(high=high, low=low):
                outfit = compose_v4_day(needs(high, low))["outfit"]
                self.assertEqual((outfit["base"], outfit["mid"], outfit["bottom"]), ([base], mid, bottom))

    def test_thin_jacket_and_wind_precedence(self):
        for high, low, expected in ((26, 15, ["thin_jacket"]), (26.01, 15, []), (25, 15.01, [])):
            self.assertEqual(compose_v4_day(needs(high, low))["outfit"]["shell"], expected)
        outfit = compose_v4_day(needs(24, 15, nighttime={"wind_speed_ms": 6}))["outfit"]
        self.assertEqual((outfit["shell"], outfit["mid"]), (["shell_jacket"], []))

    def test_cold_layering_and_capacity(self):
        rain = Condition("小雨")
        eligible = compose_v4_day(needs(2, -8, nighttime={"wind_speed_ms": 10, "condition": rain}))
        outfit = eligible["outfit"]
        self.assertEqual(sum(map(len, outfit.values())), 6)
        self.assertEqual(outfit["base"], ["sweatshirt"])
        self.assertEqual(outfit["mid"], ["down_jacket"])
        self.assertEqual(outfit["bottom"], ["long_johns", "trousers"])
        self.assertEqual(outfit["accessories"], ["umbrella"])
        for high, low, bottom in ((13, 3, ["long_johns", "trousers"]), (13.01, 3, ["trousers"]),
                                  (12, 3.01, ["trousers"])):
            self.assertEqual(compose_v4_day(needs(high, low))["outfit"]["bottom"], bottom)
        windy = compose_v4_day(needs(2, -8, daytime={"wind_speed_ms": 9.99}))
        self.assertEqual(windy["availability"], "available")
        self.assertEqual((windy["outfit"]["mid"], windy["outfit"]["shell"]), ([], ["shell_jacket"]))

    def test_c07_unavailable_does_not_change_d07_contract(self):
        windy = needs(24, 15, nighttime={"wind_speed_ms": 6})
        available = compose_v4_day(windy)
        incomplete = available["outfit"] | {"shell": []}
        validate_v4_day(available | {"outfit": incomplete, "unmet_needs": ["wind_protection"]})
        with patch("yihou_weather.outfit_composer._compose_outfit", return_value=incomplete):
            unavailable = compose_v4_day(windy)
        self.assertEqual((unavailable["availability"], unavailable["outfit"], unavailable["unmet_needs"]),
                         ("unavailable", None, []))
        self.assertEqual(unavailable["weather_needs"]["wind_protection"], "required")
        with patch("yihou_weather.outfit_composer._compose_outfit", side_effect=RuntimeError("engineering error")):
            with self.assertRaises(RuntimeError):
                compose_v4_day(windy)

    def test_unknown_is_publishable_and_missing_extrema_are_not(self):
        record = compose_v4_day(needs(24, 15, daytime={"wind_gust_ms": None}))
        self.assertEqual((record["availability"], record["weather_needs"]["wind_protection"]),
                         ("available", "unknown"))
        record = compose_v4_day(replace(needs(24, 15), temp_max_c=None, thermal_level=None))
        self.assertIsNone(record["outfit"])
        self.assertEqual(record["availability"], "unavailable")
