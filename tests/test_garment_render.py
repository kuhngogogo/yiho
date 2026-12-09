import io
import json
import re
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from struct import unpack_from
from unittest.mock import patch

from PIL import Image, ImageDraw

from fixtures.render_sample import preview_sample
from yihou_weather.cache import CacheStatus
from yihou_weather.garment_assets import ASSET_ROOT, SIZES, InvalidLibrary, Resolver, garment_resolver
from yihou_weather.recommendation_contract import GARMENT_IDS
from yihou_weather.render import _Screen, _font, render_weather_screen

FIXTURES = Path(__file__).parent / "fixtures"
VALID = json.loads((FIXTURES / "recommendation_contract_valid.json").read_text())
INVALID = json.loads((FIXTURES / "recommendation_contract_invalid.json").read_text())
GEOMETRY = {
    "two": (64, ((124, 122), (276, 122))),
    "three": (56, ((75, 126), (200, 126), (325, 126))),
    "four": (40, ((124, 105), (276, 105), (124, 170), (276, 170))),
    "five": (36, ((75, 107), (200, 107), (325, 107), (137, 172), (263, 172))),
    "six": (36, ((75, 107), (200, 107), (325, 107), (75, 172), (200, 172), (325, 172))),
}


class AssetTest(unittest.TestCase):
    def test_all_ids_sizes_and_modes(self):
        resolver = Resolver()
        catalog = (FIXTURES.parents[1] / "docs" / "garment-system.md").read_text().split("### 4.2")[0]
        expected_names = {garment_id: name for name, garment_id in re.findall(
            r"^\| [^|]+ \| ([^|]+) \| `([a-z_]+)` \|", catalog, re.M
        )}
        self.assertEqual({garment_id: resolver.name(garment_id) for garment_id in GARMENT_IDS}, expected_names)
        for garment_id in GARMENT_IDS:
            for size in SIZES:
                with self.subTest(garment_id=garment_id, size=size):
                    icon = resolver.load_icon(garment_id, size)
                    self.assertEqual((icon.mode, icon.size), ("1", (size, size)))
        self.assertEqual(len(resolver._icons), 48)

    def test_cache_decodes_once_and_returns_independent_images(self):
        resolver = Resolver()
        with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read, \
             patch("yihou_weather.garment_assets.Image.open", wraps=Image.open) as decode:
            with ThreadPoolExecutor(max_workers=4) as executor:
                images = list(executor.map(lambda _: resolver.load_icon("fleece", 36), range(8)))
            original = images[0].tobytes()
            images[0].paste(255, (0, 0, 36, 36))
            self.assertEqual(resolver.load_icon("fleece", 36).tobytes(), original)
            for garment_id, size in (("fleece", 40), ("umbrella", 36)):
                resolver.load_icon(garment_id, size)
            self.assertEqual((read.call_count, decode.call_count), (3, 3))
        self.assertIs(garment_resolver(), garment_resolver())

    def test_bad_manifest_and_missing_or_corrupt_resources_fail(self):
        cases = {
            "missing_png": "Missing or unsafe resource",
            "missing_svg": "Missing or unsafe resource",
            "corrupt": "SHA-256 mismatch",
            "wrong_size": "Wrong PNG size",
            "wrong_mode": "PNG is not strict 1-bit",
            "escape": "Invalid resource path",
            "duplicate": "Duplicate garment_id",
            "version": "Unsupported manifest version",
        }
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "assets"
                shutil.copytree(ASSET_ROOT, root, copy_function=shutil.copyfile)
                manifest = root / "manifest.json"
                data = json.loads(manifest.read_text())
                fleece = next(item for item in data["garments"] if item["garment_id"] == "fleece")
                if case == "missing_png":
                    (root / fleece["png"][0]["path"]).unlink()
                elif case == "missing_svg":
                    (root / fleece["svg"]["path"]).unlink()
                elif case == "corrupt":
                    (root / fleece["png"][0]["path"]).write_bytes(b"invalid")
                elif case in ("wrong_size", "wrong_mode"):
                    path = root / fleece["png"][0]["path"]
                    if case == "wrong_size":
                        Image.new("1", (35, 35), 1).save(path)
                    else:
                        Image.new("L", (36, 36), 255).save(path)
                    fleece["png"][0]["sha256"] = sha256(path.read_bytes()).hexdigest()
                elif case == "escape":
                    fleece["png"][0]["path"] = "../other.png"
                elif case == "duplicate":
                    data["garments"].append(fleece)
                else:
                    data["schema_version"] = True
                manifest.write_text(json.dumps(data))
                with self.assertRaisesRegex(InvalidLibrary, cases[case]):
                    Resolver(root).load_icon("fleece", 36)

    def test_unknown_id_and_size_fail(self):
        resolver = Resolver()
        with self.assertRaisesRegex(InvalidLibrary, "Unknown garment_id"):
            resolver.load_icon("抓绒衣", 36)
        with self.assertRaisesRegex(InvalidLibrary, "Unsupported icon size"):
            resolver.load_icon("fleece", 18)


class GarmentRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle, _ = preview_sample()

    def render(self, recommendation):
        return render_weather_screen(self.bundle, status=CacheStatus.FRESH, recommendation=recommendation)

    def test_v4_exact_icons_geometry_label_order_and_footer(self):
        resolver = garment_resolver()
        footer = None
        layouts = GEOMETRY | {
            "layered_trousers": GEOMETRY["three"],
            "six_layered_bottom": GEOMETRY["six"],
        }
        for key, (size, slots) in layouts.items():
            with self.subTest(layout=key):
                rec = VALID[key]
                items = [item for slot in ("base", "mid", "shell", "bottom", "accessories")
                         for item in rec["outfit"][slot]]
                image = self.render(rec)
                self.assertEqual((image.size, image.mode), ((400, 300), "1"))
                for garment_id, (x, y) in zip(items, slots, strict=True):
                    self.assertEqual(image.crop((x-size//2, y, x+size//2, y+size)).tobytes(),
                                     resolver.load_icon(garment_id, size).tobytes())
                    label_start = 193 if len(slots) <= 3 else (147 if y < 150 else 212)
                    expected = Image.new("1", (108, 18), 1)
                    ImageDraw.Draw(expected).text((54, 0), resolver.name(garment_id),
                                                  font=_font(16, True), fill=0, anchor="mt")
                    self.assertEqual(image.crop((x-54, label_start, x+54, label_start+18)).tobytes(),
                                     expected.tobytes())
                strip = image.crop((0, 234, 400, 300)).tobytes()
                if footer is None:
                    footer = strip
                self.assertEqual(strip, footer)
                output = io.BytesIO()
                image.save(output, format="PNG")
                self.assertEqual(unpack_from(">IIBB", output.getvalue(), 16), (400, 300, 1, 0))
        self.assertEqual(VALID["six"]["outfit"]["mid"], ["down_jacket"])
        self.assertEqual(VALID["six"]["outfit"]["shell"], ["shell_jacket"])

    def test_zero_outfit_states_and_six_weather_labels(self):
        for key in ("future_unavailable", "history_not_applicable"):
            with self.subTest(state=key), patch("yihou_weather.render.garment_resolver") as resolver:
                messages = []
                draw_text = _Screen.text

                def record(screen, text, box, size, **kwargs):
                    messages.append(text)
                    return draw_text(screen, text, box, size, **kwargs)

                with patch.object(_Screen, "text", record):
                    self.render(VALID[key])
                resolver.assert_not_called()
                self.assertIn("今天", messages)
                for day in (*self.bundle.days[:2], *self.bundle.days[3:]):
                    self.assertIn(day.date.strftime("%m/%d"), messages)
                self.assertIn("暂无穿搭建议" if key == "future_unavailable" else "今日穿搭不适用", messages)

    def test_invalid_outfits_fail_before_opening_resources(self):
        keys = ("zero_items", "one_item", "seven_items", "wrong_slot", "unknown_id", "duplicate_id",
                "down_jacket_in_shell", "shell_jacket_in_mid", "unavailable_with_outfit", "history_with_outfit",
                "bottom_inner_with_shorts")
        with patch("yihou_weather.render.garment_resolver") as resolver:
            for key in keys:
                with self.subTest(name=key), self.assertRaises(ValueError):
                    self.render(INVALID[key])
            with self.assertRaisesRegex(ValueError, "2–6"):
                self.render(INVALID["seven_across_slots"])
            with self.assertRaisesRegex(ValueError, "schema_version"):
                self.render(INVALID["historical_v2_single_bottom"])
            resolver.assert_not_called()
