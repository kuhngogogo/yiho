import io
import struct
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from PIL import Image, ImageChops

from fixtures.render_sample import final_previews, preview_sample
from yihou_weather.cache import CacheStatus
from yihou_weather.models import Condition, WeatherDataError
from yihou_weather.outfit import outfits_to_json
from yihou_weather.render import (
    SIZE,
    _Screen,
    _garments,
    render_unavailable_screen,
    render_weather_screen,
)


class FinalRenderTest(unittest.TestCase):
    def setUp(self):
        self.bundle, self.outfits = preview_sample()

    def capture(self, status=CacheStatus.FRESH, *, bundle=None, outfits=None, **kwargs):
        records = []
        draw = _Screen.text

        def record(screen, text, box, size, **options):
            if text:
                records.append((text, box, size))
            return draw(screen, text, box, size, **options)

        with patch.object(_Screen, "text", new=record):
            image = render_weather_screen(
                self.bundle if bundle is None else bundle,
                self.outfits if outfits is None else outfits,
                status=status, **kwargs,
            )
        return image, records

    def test_fresh_forecast_labels_six_dates_and_four_full_outfits(self):
        _, records = self.capture()
        texts = [text for text, _, _ in records]
        self.assertIn("正常更新", texts)
        self.assertIn("TODAY", texts)
        self.assertIn("历史", texts)
        self.assertIn("预报", texts)
        for day in self.bundle.days:
            self.assertIn(day.date.strftime("%m/%d"), texts)
        for outfit in self.outfits[:2]:
            self.assertIsNone(outfit.outfit_advice)
        for row, outfit in enumerate(self.outfits[2:]):
            left, top, bottom = (136, 64, 105) if row == 0 else (63, 206 + (row - 1) * 27, 233 + (row - 1) * 27)
            rendered = "".join(text for text, box, _ in records if box[0] == left and top <= box[1] < bottom)
            self.assertEqual(rendered, _garments(outfit.outfit_advice)[0])

    def test_delayed_retains_old_update_time_and_advice(self):
        _, records = self.capture(CacheStatus.DELAYED)
        texts = [text for text, _, _ in records]
        self.assertIn("数据延迟", texts)
        self.assertIn("上次更新 07:30", texts)
        self.assertIn("今日穿衣建议", texts)
        self.assertIn("TODAY", texts)

    def test_invalid_cache_states_suppress_all_temperatures_and_outfits(self):
        for status, label in (
            (CacheStatus.EXPIRED, "天气数据过期"),
            (CacheStatus.WINDOW_STALE, "日期窗口失效"),
            (CacheStatus.CLOCK_INVALID, "系统时间异常"),
            (CacheStatus.UNAVAILABLE, "无可用天气数据"),
        ):
            with self.subTest(status=status):
                _, records = self.capture(status)
                texts = [text for text, _, _ in records]
                self.assertIn(label, texts)
                self.assertNotIn("TODAY", texts)
                self.assertNotIn("今日穿衣建议", texts)
                self.assertNotIn("未来三天穿着", texts)
                self.assertFalse(any("°" in text or "＋" in text for text in texts))

    def test_stale_window_uses_external_current_date_and_dates_old_update(self):
        _, records = self.capture(CacheStatus.WINDOW_STALE,
                                  current_date=self.bundle.window_anchor_date + timedelta(days=1))
        texts = [text for text, _, _ in records]
        self.assertIn("2026.12.02", texts)
        self.assertIn("上次更新 12/01 07:30", texts)
        self.assertNotIn("2026.12.01", texts)

    def test_clock_invalid_does_not_display_supplied_current_date(self):
        _, records = self.capture(CacheStatus.CLOCK_INVALID, current_date=self.bundle.window_anchor_date)
        self.assertNotIn("2026.12.01", [text for text, _, _ in records])

    def test_unavailable_can_be_rendered_without_any_weather_model(self):
        image = render_unavailable_screen()
        self.assertEqual((image.size, image.mode), (SIZE, "1"))
        with self.assertRaisesRegex(ValueError, "requires weather"):
            render_unavailable_screen(status=CacheStatus.FRESH)

    def test_long_garment_text_wraps_with_all_clothing_categories_present(self):
        outfits = list(self.outfits)
        for index in (2, 4):
            advice = replace(outfits[index].outfit_advice, upper_body="保暖内搭＋厚毛衣",
                             outerwear="羽绒服或厚棉服（选防风款）", lower_body="加绒长裤或保暖裤",
                             rain_gear="雨伞", wind_protection="防风", layering_note="叠穿")
            outfits[index] = replace(outfits[index], outfit_advice=advice)
        _, records = self.capture(outfits=tuple(outfits))
        for index, left, top, bottom in ((2, 136, 64, 105), (4, 63, 233, 260)):
            lines = [text for text, box, _ in records if box[0] == left and top <= box[1] < bottom]
            self.assertEqual(len(lines), 2)
            self.assertEqual("".join(lines), _garments(outfits[index].outfit_advice)[0])
            self.assertFalse(any(text.startswith(("＋", "／")) for text in lines))

    def test_extreme_signed_temperatures_are_not_clipped_or_truncated(self):
        days = tuple(replace(day, temp_max_c=123, temp_min_c=-123) for day in self.bundle.days)
        _, records = self.capture(bundle=replace(self.bundle, days=days))
        texts = [text for text, _, _ in records]
        self.assertEqual(texts.count("123°"), 7)
        self.assertEqual(texts.count("-123°"), 6)
        self.assertIn("最低 -123°", texts)

    def test_long_weather_descriptions_fit_and_ellipsis_is_weather_only(self):
        days = list(self.bundle.days)
        days[2] = replace(days[2], condition=Condition("雷阵雨伴有冰雹"))
        days[3] = replace(days[3], condition=Condition("大到暴雨并伴有短时强降雨和局地雷暴大风"))
        _, records = self.capture(bundle=replace(self.bundle, days=tuple(days)))
        texts = [text for text, _, _ in records]
        self.assertIn("雷阵雨伴有冰雹", texts)
        self.assertTrue(any(text.endswith("…") for text in texts))
        self.assertFalse(any(text.endswith("…") for text, box, _ in records if box[1] >= 206))

    def test_combined_alerts_and_false_alerts_leave_no_placeholder(self):
        outfits = list(self.outfits)
        advice = replace(outfits[3].outfit_advice, wind_protection="防风", layering_note="叠穿")
        outfits[3] = replace(outfits[3], outfit_advice=advice)
        _, records = self.capture(outfits=tuple(outfits))
        alerts = "".join(text for text, box, _ in records if box[0] == 314 and 206 <= box[1] < 233)
        self.assertIn("带伞", alerts)
        self.assertIn("防风", alerts)
        self.assertIn("叠穿", alerts)
        self.assertFalse(any(box[0] == 314 and 260 <= box[1] < 287 for _, box, _ in records))

    def test_optional_advice_missing_and_required_fields_fail_safely(self):
        outfits = (*self.outfits[:2], replace(self.outfits[2], outfit_advice=None), *self.outfits[3:])
        _, records = self.capture(outfits=outfits)
        self.assertIn("暂无建议", [text for text, _, _ in records])
        with self.assertRaisesRegex(ValueError, "dates must match"):
            self.capture(outfits=self.outfits[:-1])
        with self.assertRaisesRegex(ValueError, "current screen date"):
            self.capture(current_date=self.bundle.window_anchor_date + timedelta(days=1))
        with self.assertRaises(WeatherDataError):
            replace(self.bundle.days[2], temp_max_c=None)
        invalid = (replace(self.outfits[0], outfit_advice=self.outfits[2].outfit_advice), *self.outfits[1:])
        with self.assertRaisesRegex(ValueError, "forecast day"):
            self.capture(outfits=invalid)

    def test_optional_evening_jacket_remains_visible_on_warm_days(self):
        outfits = list(self.outfits)
        for index in (2, 4):
            advice = replace(outfits[index].outfit_advice, upper_body="透气短袖",
                             outerwear=None, lower_body="普通长裤",
                             layering_note="早晚加穿薄外套，午间可脱下外层")
            outfits[index] = replace(outfits[index], outfit_advice=advice)
        _, records = self.capture(outfits=tuple(outfits))
        self.assertTrue(any("早晚加穿薄外套" in text for text, box, _ in records if box[0] == 136))
        rendered = "".join(text for text, box, _ in records if box[0] == 63 and 233 <= box[1] < 260)
        self.assertIn("早晚加穿薄外套", rendered)

    def test_five_pngs_decode_with_1bit_ihdr_and_only_black_or_white(self):
        decoded = {}
        for name, screen in final_previews(self.bundle, self.outfits):
            with self.subTest(name=name):
                file = io.BytesIO()
                screen.save(file, format="PNG")
                self.assertEqual(struct.unpack_from(">IIBB", file.getvalue(), 16), (400, 300, 1, 0))
                file.seek(0)
                with Image.open(file) as reopened:
                    reopened.verify()
                file.seek(0)
                with Image.open(file) as reopened:
                    reopened.load()
                    self.assertEqual((reopened.format, reopened.size, reopened.mode), ("PNG", SIZE, "1"))
                    self.assertEqual({pixel for _, pixel in reopened.getcolors(2)}, {0, 255})
                    decoded[name] = reopened.copy()
        self.assertEqual(len(decoded), 5)
        fresh = decoded["yihou-weather-fresh.png"]
        self.assertIsNone(ImageChops.difference(fresh, decoded["yihou-weather-a-plus.png"]).getbbox())
        for state in ("delayed", "expired", "unavailable"):
            self.assertIsNotNone(ImageChops.difference(fresh, decoded[f"yihou-weather-{state}.png"]).getbbox())

    def test_a_plus_never_fetches_cache_or_recalculates_advice(self):
        before = self.bundle.to_json(), outfits_to_json(self.outfits)
        with patch("requests.sessions.Session.send", side_effect=AssertionError("network")), \
             patch("yihou_weather.cache.WeatherCache.read", side_effect=AssertionError("cache")), \
             patch("yihou_weather.outfit.recommend_outfits", side_effect=AssertionError("rules")):
            self.capture()
        self.assertEqual((self.bundle.to_json(), outfits_to_json(self.outfits)), before)
