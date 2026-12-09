"""Synthetic choices and weather for offline F2 acceptance, without production thresholds."""

import io
import itertools
import unittest
from dataclasses import replace
from functools import partial
from struct import unpack_from
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from fixtures.render_sample import weather_sample
from test_garment_render import GEOMETRY
import test_recommendation_contract as contract_tests
from yihou_weather.cache import CachedWeather, CacheStatus
from yihou_weather.garment_assets import garment_resolver
from yihou_weather.outfit_composer import GarmentChoices, compose_day, recommend_v2
from yihou_weather.recommendation_contract import GARMENT_IDS, display_garment_ids
from yihou_weather.render import _font, render_cached_v2_screen
from yihou_weather.requirement_engine import Need, RequirementRules, evaluate_day

# These fixture choices exercise every Catalog ID. They are not a T1–T6 policy.
CHOICES = {
    "T1": GarmentChoices("tshirt_short", "shorts"),
    "T2": GarmentChoices("tshirt_long", "shorts", thin_jacket=True),
    "T3": GarmentChoices("sweatshirt", "trousers", ("fleece",), thin_jacket=True),
    "T4": GarmentChoices("tshirt_long", "trousers", ("fleece",), thin_jacket=True, long_johns=True),
    "T5": GarmentChoices("sweatshirt", "trousers", ("fleece",), thermal_underwear=True),
    "T6": GarmentChoices("tshirt_long", "trousers", ("down_jacket", "fleece"),
                         thin_jacket=True, long_johns=True, thermal_underwear=True),
}

GRADES = {(35, 26): "T1", (28, 18): "T2", (22, 17): "T3",
          (17, 5): "T4", (9, 1): "T5", (0, -8): "T6"}
RULES = RequirementRules(
    thermal_level=lambda high, low: GRADES.get((high, low)),
    temperature_range=lambda delta: delta >= 10,
    gust=lambda gust: gust >= 12,
    rain_probability=lambda probability, _: probability >= 0.8,
    extreme_cold=lambda high, low: high <= 0 and low <= -8,
    strong_wind=lambda detail: (None if detail.nighttime.wind_gust_ms is None
                                else detail.nighttime.wind_gust_ms >= 18),
)
LAYOUTS = ("T1", "T2", "T3", "T4", "T6")


def select_test_choices(needs):
    return CHOICES.get(needs.thermal_level)


def sample_weather(grade, *, wind=None, rain=None, bundle=None):
    bundle = weather_sample() if bundle is None else bundle
    today = bundle.days[2]
    forecast = today.forecast_detail
    high, low = next(pair for pair, value in GRADES.items() if value == grade)
    forecast = replace(
        forecast, daytime=replace(forecast.daytime, wind_gust_ms=None, precip_probability=None),
        nighttime=replace(forecast.nighttime, wind_gust_ms=wind, precip_probability=rain),
    )
    today = replace(today, temp_max_c=high, temp_min_c=low, forecast_detail=forecast)
    return CachedWeather(CacheStatus.FRESH, replace(bundle, days=(*bundle.days[:2], today, *bundle.days[3:])))


def layout_cases(bundle):
    for count, grade in enumerate(LAYOUTS, 2):
        weather = sample_weather(grade, wind=18 if count == 6 else None,
                                 rain=0.8 if count == 6 else None, bundle=bundle)
        yield str(count), count, weather, partial(recommend_v2, rules=RULES, select=select_test_choices)
    weather = sample_weather("T6", bundle=bundle)
    yield "layered-trousers", 3, weather, partial(
        recommend_v2, rules=RULES,
        select=lambda needs: GarmentChoices("tshirt_long", "trousers", long_johns=True)
        if needs.day_role == "today" else None,
    )


class OutfitComposerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = weather_sample()

    def record(self, grade, *, wind=None, rain=None, select=select_test_choices):
        weather = sample_weather(grade, wind=wind, rain=rain, bundle=self.bundle)
        return recommend_v2(weather, rules=RULES, select=select)[2]

    def test_all_thermal_grades_and_twelve_catalog_ids(self):
        ids = set()
        for grade, choices in CHOICES.items():
            with self.subTest(grade=grade):
                record = self.record(grade, wind=18 if grade == "T6" else None,
                                     rain=0.8 if grade == "T6" else None)
                self.assertEqual(record["thermal_level"], grade)
                self.assertEqual(record["availability"], "available")
                self.assertEqual(record["outfit"]["base"][-1], choices.base_top)
                self.assertEqual(record["outfit"]["bottom"][-1], choices.outer_bottom)
                ids.update(display_garment_ids(record))
        self.assertEqual(ids, GARMENT_IDS)

    def test_weather_protection_independent_with_unknown_preserved(self):
        for wind, rain in itertools.product((False, True), repeat=2):
            with self.subTest(wind=wind, rain=rain):
                rec = self.record("T1", wind=12 if wind else None, rain=0.8 if rain else None)
                outfit = rec["outfit"]
                self.assertEqual(outfit["shell"], ["shell_jacket"] if wind else [])
                self.assertEqual(outfit["accessories"], ["umbrella"] if rain else [])
                self.assertEqual(rec["weather_needs"], {
                    "wind_protection": "required" if wind else "unknown",
                    "rain_protection": "required" if rain else "unknown",
                })
                self.assertEqual("gust" in rec["reasons"], wind)
                self.assertNotIn("wind", rec["reasons"])
                self.assertEqual("precipitation" in rec["reasons"], rain)

    def test_not_required_preserves_machine_value_and_does_not_add_protection(self):
        needs = replace(evaluate_day(self.bundle.days[2]), thermal_level="T1",
                        wind_protection=Need.NOT_REQUIRED, rain_protection=Need.NOT_REQUIRED)
        record = compose_day(needs, select=lambda _: CHOICES["T1"])
        self.assertEqual(display_garment_ids(record), ("tshirt_short", "shorts"))
        self.assertEqual(set(record["weather_needs"].values()), {"not_required"})
        self.assertEqual(record["unmet_needs"], [])

    def test_confirmed_wind_protection_replaces_thin_jacket(self):
        self.assertEqual(self.record("T2", wind=12)["outfit"]["shell"], ["shell_jacket"])
        self.assertEqual(self.record("T2")["outfit"]["shell"], ["thin_jacket"])

    def test_delta_can_select_a_removable_layer_without_changing_grade(self):
        def select(needs):
            return replace(CHOICES["T2"], thin_jacket=needs.temperature_range is Need.REQUIRED)

        weather = sample_weather("T2", bundle=self.bundle)
        large = recommend_v2(weather, rules=RULES, select=select)[2]
        small_rules = replace(RULES, temperature_range=lambda _: False)
        small = recommend_v2(weather, rules=small_rules, select=select)[2]
        self.assertEqual(large["thermal_level"], small["thermal_level"])
        self.assertIn("temperature_range", large["reasons"])
        self.assertEqual(large["outfit"]["shell"], ["thin_jacket"])
        self.assertEqual(small["outfit"]["shell"], [])

    def test_special_pair_and_ranked_alternative(self):
        for cold, strong in itertools.product((Need.REQUIRED, Need.NOT_REQUIRED, Need.UNKNOWN), repeat=2):
            with self.subTest(cold=cold, strong=strong):
                needs = replace(evaluate_day(self.bundle.days[2]), thermal_level="T6",
                                wind_protection=Need.REQUIRED, extreme_cold=cold, strong_wind=strong)
                outfit = compose_day(needs, select=select_test_choices)["outfit"]
                self.assertEqual(outfit["shell"], ["shell_jacket"])
                allowed = cold is Need.REQUIRED and strong is Need.REQUIRED
                self.assertEqual(outfit["mid"], ["down_jacket" if allowed else "fleece"])

    def test_seven_eligible_items_keep_autumn_layer_and_both_protections(self):
        rec = self.record("T6", wind=18, rain=0.8)
        self.assertEqual(display_garment_ids(rec),
                         ("tshirt_long", "down_jacket", "shell_jacket", "long_johns", "trousers", "umbrella"))
        self.assertEqual(rec["unmet_needs"], [])
        both_fit = self.record("T6", wind=18)["outfit"]
        self.assertEqual(both_fit["base"], ["thermal_underwear", "tshirt_long"])
        self.assertEqual(both_fit["bottom"], ["long_johns", "trousers"])
        without_autumn = self.record("T6", wind=18, rain=0.8,
            select=lambda _: replace(CHOICES["T6"], long_johns=False))["outfit"]
        self.assertEqual(without_autumn["base"], ["thermal_underwear", "tshirt_long"])
        self.assertEqual(without_autumn["bottom"], ["trousers"])

    def test_partial_coverage_without_legal_mid_keeps_essential_protection(self):
        rec = self.record("T6", wind=12, rain=0.8,
                          select=lambda _: replace(CHOICES["T6"], mid_candidates=("down_jacket",)))
        self.assertEqual(rec["availability"], "available")
        self.assertEqual(rec["outfit"]["mid"], [])
        self.assertEqual(rec["outfit"]["shell"], ["shell_jacket"])
        self.assertEqual(rec["outfit"]["accessories"], ["umbrella"])
        self.assertEqual(rec["unmet_needs"], [])

    def test_rejects_illegal_choices_instead_of_publishing_them(self):
        for top, bottom, mid in (
            ("thermal_underwear", "shorts", ()), ("tshirt_short", "long_johns", ()),
            ("retired_id", "shorts", ()), ("tshirt_long", "shorts", ("umbrella",)),
            ("tshirt_long", "shorts", ("fleece", "fleece")),
        ):
            with self.subTest(top=top, bottom=bottom, mid=mid),                     self.assertRaisesRegex(ValueError, "Catalog"):
                GarmentChoices(top, bottom, mid)

    def test_rejects_shorts_with_long_johns_from_policy(self):
        with self.assertRaisesRegex(ValueError, "trousers with long_johns"):
            self.record("T1", select=lambda _: replace(CHOICES["T1"], long_johns=True))

    def test_history_and_absent_thermal_evidence(self):
        weather = sample_weather("T1", wind=12, rain=0.8, bundle=self.bundle)
        no_thermal = replace(RULES, thermal_level=None)
        for choices in (None, CHOICES["T1"]):
            with self.subTest(policy_result=choices):
                selection = Mock(return_value=choices)
                records = recommend_v2(weather, rules=no_thermal, select=selection)
                selection.assert_not_called()
                for record in records[:2]:
                    self.assertEqual(record["availability"], "not_applicable")
                    self.assertIsNone(record["outfit"])
                    self.assertIsNone(record["weather_needs"])
                    self.assertEqual(record["unmet_needs"], [])
                for record in records[2:]:
                    self.assertIsNone(record["thermal_level"])
                    self.assertEqual(record["availability"], "unavailable")
                    self.assertIsNone(record["outfit"])
                    self.assertEqual(record["unmet_needs"], [])
                self.assertEqual(records[2]["weather_needs"], {
                    "wind_protection": "required",
                    "rain_protection": "required",
                })

    def test_unusable_cache_skips_selection(self):
        selection = Mock()
        weather = CachedWeather(CacheStatus.EXPIRED, self.bundle)
        self.assertEqual(recommend_v2(weather, rules=RULES, select=selection), ())
        selection.assert_not_called()

    @unittest.skipUnless(contract_tests.Draft202012Validator, "Draft 2020-12 validator unavailable")
    def test_real_composer_output_validates_under_v3_schema(self):
        validator = contract_tests.Draft202012Validator(
            contract_tests.SCHEMA, format_checker=contract_tests.FormatChecker(),
        )
        for name, _, weather, producer in layout_cases(self.bundle):
            with self.subTest(layout=name):
                for record in producer(weather):
                    validator.validate(record)

    def test_render_composed_pages_with_exact_assets_labels_and_weather_strip(self):
        layouts = ("two", "three", "four", "five", "six")
        resolver = garment_resolver()
        no_outfit = partial(recommend_v2, rules=RULES, select=lambda _: None)
        for name, count, weather, producer in layout_cases(self.bundle):
            with self.subTest(layout=name):
                record = producer(weather)[2]
                ids = display_garment_ids(record)
                self.assertEqual(len(ids), count)
                if count == 6:
                    self.assertEqual(ids[-3:], ("long_johns", "trousers", "umbrella"))
                if name == "layered-trousers":
                    self.assertEqual(ids[-2:], ("long_johns", "trousers"))
                image = render_cached_v2_screen(weather, producer)
                comparison = render_cached_v2_screen(weather, no_outfit)
                weather_strip = (0, 234, 400, 300)
                self.assertEqual(image.crop(weather_strip).tobytes(),
                                 comparison.crop(weather_strip).tobytes())
                stream = io.BytesIO()
                image.save(stream, "PNG")
                self.assertEqual(unpack_from(">IIBB", stream.getvalue(), 16), (400, 300, 1, 0))
                with Image.open(stream) as decoded:
                    decoded.load()
                    self.assertEqual((decoded.mode, decoded.size), ("1", (400, 300)))
                size, positions = GEOMETRY[layouts[count - 2]]
                for garment, (x, y) in zip(ids, positions, strict=True):
                    icon = image.crop((x-size//2, y, x+size//2, y+size))
                    self.assertEqual(icon.tobytes(), resolver.load_icon(garment, size).tobytes())
                    label_y = 193 if count <= 3 else (147 if y < 150 else 212)
                    label = Image.new("1", (108, 18), 1)
                    ImageDraw.Draw(label).text((54, 0), resolver.name(garment),
                                               font=_font(16, True), fill=0, anchor="mt")
                    self.assertEqual(image.crop((x-54, label_y, x+54, label_y+18)).tobytes(),
                                     label.tobytes())

    def test_contract_guard_rejects_injected_seventh_garment_before_asset_access(self):
        weather = sample_weather("T6", wind=18, rain=0.8, bundle=self.bundle)

        def broken_producer(snapshot):
            records = recommend_v2(snapshot, rules=RULES, select=select_test_choices)
            records[2]["outfit"]["base"].insert(0, "thermal_underwear")
            return records

        with patch("yihou_weather.render.garment_resolver") as resolver:
            with self.assertRaisesRegex(ValueError, "2–6"):
                render_cached_v2_screen(weather, broken_producer)
            resolver.assert_not_called()
