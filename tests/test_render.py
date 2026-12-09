import io
import struct
import unittest
from dataclasses import replace
from unittest.mock import patch

from PIL import Image, ImageChops

from fixtures.render_sample import preview_sample
from yihou_weather.models import Condition
from yihou_weather.outfit import outfits_to_json
from yihou_weather.render import SIZE, _Screen, _font, render_weather


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.weather, self.outfits = preview_sample()

    def test_both_layouts_are_decodable_1bit_grayscale_png(self):
        for layout in ("a", "b"):
            with self.subTest(layout=layout):
                output = io.BytesIO()
                original = render_weather(self.weather, self.outfits, layout=layout, synthetic=True)
                original.save(output, format="PNG")
                self.assertEqual(struct.unpack_from(">IIBB", output.getvalue(), 16), (400, 300, 1, 0))
                output.seek(0)
                with Image.open(output) as opened:
                    opened.verify()
                output.seek(0)
                with Image.open(output) as opened:
                    opened.load()
                    self.assertEqual((opened.format, opened.size, opened.mode), ("PNG", SIZE, "1"))
                    colors = {value: count for count, value in opened.getcolors(2)}
                    self.assertEqual(set(colors), {0, 255})
                    self.assertGreater(colors[255], colors[0])
                    self.assertGreater(colors[0], 4000)

    def test_layouts_render_all_dates_and_exactly_four_outfits(self):
        draw = _Screen.text
        for layout in ("a", "b"):
            lines = []

            def record(screen, value, *args, **kwargs):
                lines.append(value)
                return draw(screen, value, *args, **kwargs)

            with self.subTest(layout=layout), patch.object(_Screen, "text", new=record):
                render_weather(self.weather, self.outfits, layout=layout, synthetic=True)
                self.assertTrue(all(day.date.strftime("%m/%d") in lines for day in self.weather.days))
                self.assertIn("合成数据", lines)
                self.assertTrue(any("带伞" in line for line in lines))
                self.assertTrue(any("防风" in line for line in lines))
                self.assertEqual(sum("＋长裤" in line or "＋加绒长裤" in line for line in lines), 4)
                self.assertTrue(all(item.outfit_advice is None for item in self.outfits[:2]))

    def test_layouts_are_distinct_and_renderer_leaves_inputs_unchanged(self):
        before = self.weather.to_json(), outfits_to_json(self.outfits)
        with patch("requests.sessions.Session.send", side_effect=AssertionError("network")), \
             patch("yihou_weather.cache.WeatherCache.read", side_effect=AssertionError("cache")):
            a = render_weather(self.weather, self.outfits, layout="a")
            b = render_weather(self.weather, self.outfits, layout="b")
        self.assertIsNotNone(ImageChops.difference(a, b).getbbox())
        self.assertEqual((self.weather.to_json(), outfits_to_json(self.outfits)), before)

    def test_long_chinese_condition_and_dense_clothing_fit(self):
        days = list(self.weather.days)
        days[2] = replace(days[2], condition=Condition("雷阵雨伴有冰雹"))
        weather = replace(self.weather, days=tuple(days))
        outfits = list(self.outfits)
        for index in (2, 4):
            advice = replace(outfits[index].outfit_advice, upper_body="保暖内搭＋厚毛衣",
                             outerwear="羽绒服或厚棉服（选防风款）", lower_body="加绒长裤或保暖裤",
                             rain_gear="雨伞", wind_protection="防风", layering_note="叠穿")
            outfits[index] = replace(outfits[index], outfit_advice=advice)
        for layout in ("a", "b"):
            with self.subTest(layout=layout):
                self.assertEqual(render_weather(weather, tuple(outfits), layout=layout).size, SIZE)

    def test_bounds_and_overlap_detection_and_simplified_chinese_font(self):
        font = _font(24, False)
        self.assertEqual(font.getname()[0], "Noto Sans CJK SC")
        self.assertNotEqual(bytes(font.getmask("杭")), bytes(font.getmask("州")))
        screen = _Screen()
        screen.text("杭州", (10, 10, 80, 40), 20)
        with self.assertRaisesRegex(ValueError, "overlaps"):
            screen.text("杭州", (10, 10, 80, 40), 20)
        with self.assertRaisesRegex(ValueError, "Invalid screen region"):
            screen.text("杭州", (390, 280, 401, 300), 20)

    def test_misaligned_dates_and_historical_advice_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "dates must match"):
            render_weather(self.weather, self.outfits[::-1], layout="a")
        invalid = (replace(self.outfits[0], outfit_advice=self.outfits[2].outfit_advice), *self.outfits[1:])
        with self.assertRaisesRegex(ValueError, "forecast day"):
            render_weather(self.weather, invalid, layout="a")
