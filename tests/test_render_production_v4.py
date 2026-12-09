import io
import unittest
from dataclasses import replace
from struct import unpack_from
from unittest.mock import patch

from PIL import Image, ImageChops

from fixtures.render_sample import weather_sample
from test_production_f1 import forecast_day
from yihou_weather.cache import CachedWeather, CacheStatus
from yihou_weather.recommendation_contract import unmet_protection_codes
from yihou_weather.models import V2ForecastWeather, V2WeatherBundle
from yihou_weather.outfit_composer import recommend_production_window
from yihou_weather.render import render_production_v4_screen
from yihou_weather import render as renderer


class ProductionRendererTest(unittest.TestCase):
    def setUp(self):
        self.bundle = weather_sample()
        self.records = recommend_production_window(CachedWeather(CacheStatus.FRESH, self.bundle))
        self.outfit = {"base": ["tshirt_long"], "mid": [], "shell": [],
                       "bottom": ["trousers"], "accessories": []}

    def render(self, today):
        return render_production_v4_screen(self.bundle, self.records[:2] + (today,) + self.records[3:],
                                           status=CacheStatus.FRESH)

    def test_double_outer_notice_composes_with_legal_rain_gap(self):
        for mid, shell, rain, expected in (
            ("down_jacket", "shell_jacket", "unknown", "极冷大风时可叠穿"),
            ("down_jacket", None, "unknown", ""),
            (None, "shell_jacket", "unknown", ""),
            ("fleece", "shell_jacket", "unknown", ""),
            ("down_jacket", "shell_jacket", "required", "防护缺口：防雨 · 极冷大风时可叠穿"),
        ):
            outfit = self.outfit | {"mid": [mid] if mid else [], "shell": [shell] if shell else []}
            record = self.records[2] | {"availability": "available", "outfit": outfit,
                                       "weather_needs": {"wind_protection": "required" if shell else "unknown",
                                                         "rain_protection": rain},
                                       "unmet_needs": ["rain_protection"] if rain == "required" else []}
            with self.subTest(mid=mid, shell=shell, rain=rain), patch.object(
                renderer, "_v4_weather", wraps=renderer._v4_weather,
            ) as weather:
                image = self.render(record)
                self.assertEqual(weather.call_args.args[-1], expected)
                self.assertEqual((image.size, image.mode), ((400, 300), "1"))
            if mid == "down_jacket" and shell == "shell_jacket":
                with self.assertRaises(ValueError):
                    self.render(record | {"unmet_needs": ["wind_protection"] + record["unmet_needs"]})

    def test_fixture_pngs_fit_native_layout_and_preserve_weather_strip(self):
        options = (
            {}, {"mid": ["fleece"]}, {"mid": ["fleece"], "shell": ["shell_jacket"]},
            {"mid": ["down_jacket"], "shell": ["shell_jacket"],
             "bottom": ["long_johns", "trousers"], "accessories": ["umbrella"]},
        )
        strip = None
        for slots in options:
            record = self.records[2] | {
                "availability": "available", "outfit": self.outfit | slots,
                "weather_needs": {"wind_protection": "not_required", "rain_protection": "not_required"},
            }
            stream = io.BytesIO()
            self.render(record).save(stream, format="PNG")
            self.assertEqual(unpack_from(">IIBB", stream.getvalue(), 16), (400, 300, 1, 0))
            stream.seek(0)
            with Image.open(stream) as png:
                actual = png.crop((0, 234, 400, 300)).tobytes()
                self.assertEqual(png.mode, "1")
                self.assertTrue(strip is None or actual == strip)
                strip = actual

    def test_notice_discriminates_each_gap_and_preserves_layout(self):
        today = self.records[2] | {"availability": "available", "outfit": self.outfit}
        notice_images = set()
        for gaps in ((), ("wind_protection",), ("rain_protection",), ("wind_protection", "rain_protection")):
            weather = {key: "required" if key in gaps else "unknown"
                       for key in ("wind_protection", "rain_protection")}
            image = self.render(today | {"weather_needs": weather, "unmet_needs": list(gaps)})
            notice_images.add(image.crop((12, 60, 388, 79)).tobytes())
        self.assertEqual(len(notice_images), 4)

    def test_partial_weather_unavailable_and_legacy_rejection(self):
        source = forecast_day()
        partial = V2ForecastWeather(
            source.date, source.day_role, source.data_kind, None, source.temp_min_c,
            source.condition, source.fetched_at, forecast_detail=source.forecast_detail,
        )
        bundle = V2WeatherBundle(self.bundle.city, self.bundle.timezone, self.bundle.window_anchor_date,
                                 self.bundle.generated_at, self.bundle.days[:2] + (partial,) + self.bundle.days[3:],
                                 self.bundle.attribution)
        records = recommend_production_window(CachedWeather(CacheStatus.FRESH, bundle))
        self.assertEqual(records[2]["availability"], "unavailable")
        self.assertEqual(records[0]["availability"], "not_applicable")
        image = render_production_v4_screen(bundle, records, status=CacheStatus.FRESH)
        self.assertEqual(image.size, (400, 300))
        with self.assertRaises(ValueError):
            self.render(self.records[2] | {"schema_version": 3})

    def test_typography_marks_only_structured_protection_gaps_bold(self):
        wind, rain = "wind_protection", "rain_protection"
        for required, double, expected in (
            ((), False, ()),
            ((wind,), False, (("防护缺口：", False), ("防风", True))),
            ((rain,), False, (("防护缺口：", False), ("防雨", True))),
            ((wind, rain), False, (("防护缺口：", False), ("防风", True), ("、", False), ("防雨", True))),
            ((), True, (("极冷大风时可叠穿", False),)),
            ((wind, rain), True, (("防护缺口：", False), ("防雨", True), (" · 极冷大风时可叠穿", False))),
        ):
            outfit = self.outfit | ({"mid": ["down_jacket"], "shell": ["shell_jacket"]} if double else {})
            needs = {key: "required" if key in required else "unknown" for key in (wind, rain)}
            record = self.records[2] | {"availability": "available", "outfit": outfit, "weather_needs": needs,
                                       "unmet_needs": unmet_protection_codes(needs, outfit)}
            with self.subTest(required=required, double=double), patch.object(
                renderer, "_v4_run_ink", wraps=renderer._v4_run_ink,
            ) as shape:
                image = self.render(record)
                notice = image.crop(renderer._V4_NOTICE_BOX)
                self.assertEqual(notice.getextrema()[0] == 0, bool(expected))
                runs = [call.args[0] for call in shape.call_args_list if call.kwargs["gray"]]
                self.assertEqual(runs, [expected] if any(bold for _, bold in expected) else [])

    def test_typography_notice_advance_and_shared_baseline(self):
        runs = (("防护缺口：", False), ("防雨", True), (" · 极冷大风时可叠穿", False))
        value = "".join(text for text, _ in runs)
        screen = renderer._V4Screen(runs)
        screen.v4_notice(value)
        expected = Image.new("1", renderer.SIZE, 255)
        _, left_bearing, _ = renderer._v4_glyph_ink(runs[0][0], renderer._font(14, False), gray=True)
        pen_x = float(12 - left_bearing)
        for text, bold in runs:
            font = renderer._font(14, bold)
            mask, dx, dy = renderer._v4_glyph_ink(text, font, gray=True)
            expected.paste(0, (round(pen_x) + dx, 74 + dy), mask)
            pen_x += font.getlength(text)
        self.assertEqual(screen.image.tobytes(), expected.tobytes())

    def test_typography_notice_fits_by_shrinking_and_rejects_impossible_box(self):
        runs = (("防护缺口：", False), ("防风", True))
        screen = renderer._V4Screen(runs)
        with patch.object(renderer, "_v4_run_ink", wraps=renderer._v4_run_ink) as shape:
            screen.v4_notice("防护缺口：防风", (12, 60, 104, 79))
        self.assertEqual(shape.call_args.args[1], 13)
        self.assertEqual(screen.image.crop((104, 60, 388, 79)).convert("L").getextrema(), (255, 255))
        with self.assertRaisesRegex(ValueError, "does not fit"):
            renderer._V4Screen(runs).v4_notice("防护缺口：防风", (12, 60, 36, 79))

    def test_typography_notice_collision_falls_back_to_regular(self):
        runs = (("防护缺口：", False), ("防风", True))
        text = "防护缺口：防风"
        regular = renderer._V4Screen(())
        mixed = renderer._V4Screen(runs)
        regular.v4_notice(text)
        mixed.v4_notice(text)
        added_ink = ImageChops.logical_and(regular.image, ImageChops.invert(mixed.image.convert("L")).convert("1"))
        x, y, _, _ = added_ink.getbbox()
        expected = renderer._V4Screen(())
        candidate = renderer._V4Screen(runs)
        for screen in (expected, candidate):
            screen.image.putpixel((x, y), 0)
            screen.v4_notice(text)
        self.assertEqual(candidate.image.tobytes(), expected.image.tobytes())

    def test_typography_forecast_uses_common_baselines_and_real_minus(self):
        # The V4 renderer consumes rounded display values from the original weather model.
        first, *remaining = self.bundle.days
        self.bundle = replace(self.bundle, days=(replace(first, temp_min_c=-9, temp_max_c=2), *remaining))
        with patch.object(renderer._V4Screen, "_line", autospec=True,
                          side_effect=renderer._V4Screen._line) as line:
            self.render(self.records[2])
        by_y = {top: [call for call in line.call_args_list if call.args[2][1] == top]
                for top in (236, 276)}
        self.assertEqual([call.kwargs["baseline"] for call in by_y[236]], [252] * 6)
        self.assertEqual([call.kwargs["baseline"] for call in by_y[276]], [292] * 6)
        self.assertEqual(by_y[276][0].args[1], "−9~2°")
        self.assertTrue(all(call.kwargs["numeric"] for call in by_y[276]))
