"""Offline Pillow layouts for the NOTE4's native monochrome display."""

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .cache import CachedWeather, CacheStatus
from .garment_assets import garment_resolver
from .models import DailyWeather, WeatherBundle
from .outfit import OutfitAdvice, OutfitBundle
from .recommendation_contract import OUTFIT_SLOTS, display_garment_ids, validate_recommendation_window
from .recommendation_v4 import validate_v4_window

SIZE = (400, 300)
FONT_DIR = Path("/usr/share/fonts/opentype/noto")
FONT_INDEX = 2  # Simplified Chinese face in Ubuntu's Noto Sans CJK TTC.
Box = tuple[int, int, int, int]


@lru_cache(maxsize=32)
def _font(size: int, bold: bool) -> ImageFont.FreeTypeFont:
    weight = "Bold" if bold else "Regular"
    try:
        return ImageFont.truetype(FONT_DIR / f"NotoSansCJK-{weight}.ttc", size, index=FONT_INDEX)
    except OSError:
        raise RuntimeError("Noto Sans CJK SC is required to render the preview.") from None


class _Screen:
    def __init__(self):
        self.image = Image.new("1", SIZE, 1)
        self.draw = ImageDraw.Draw(self.image)

    def line(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.draw.line((x0, y0, x1, y1), fill=0)

    def text(self, value: str, box: Box, size: int, *, minimum: int | None = None,
             bold: bool = False, align: str = "left") -> None:
        if not value:
            return
        x, y, right, bottom = box
        if not (0 <= x < right <= SIZE[0] and 0 <= y < bottom <= SIZE[1]):
            raise ValueError(f"Invalid screen region: {box}")
        for font_size in range(size, (minimum or size) - 1, -1):
            font = _font(font_size, bold)
            left, top, ink_right, ink_bottom = self.draw.textbbox((0, 0), value, font=font)
            width, height = ink_right - left, ink_bottom - top
            if width <= right - x and height <= bottom - y:
                ink_x = {"left": x, "center": x + (right - x - width) // 2, "right": right - width}[align]
                ink_y = y + (bottom - y - height) // 2
                if self.image.crop((ink_x, ink_y, ink_x + width, ink_y + height)).getextrema()[0] == 0:
                    raise ValueError(f"Text overlaps existing ink: {value}")
                self.draw.text((ink_x - left, ink_y - top), value, font=font, fill=0)
                return
        raise ValueError(f"Text does not fit its display region: {value}")


def _date(day: DailyWeather) -> str:
    return day.date.strftime("%m/%d")


def _temperature(value: float) -> str:
    return f"{value:.0f}°"


def _range(day: DailyWeather) -> str:
    return f"{_temperature(day.temp_max_c)}/{_temperature(day.temp_min_c)}"


def _clothes(value: str) -> str:
    # Keep alternatives readable without consuming a full ideograph for the conjunction.
    return value.replace("（选防风款）", "").replace("（也可选短裤）", "／短裤").replace("或", "／")


def _garments(advice: OutfitAdvice) -> tuple[str, str]:
    items = tuple(_clothes(item) for item in (advice.upper_body, advice.outerwear, advice.lower_body) if item)
    return "＋".join(items), "＋".join(item.split("／", 1)[0] for item in items)


def _alerts(advice: OutfitAdvice) -> str:
    return " · ".join(label for enabled, label in (
        (advice.rain_gear, "带伞"), (advice.wind_protection, "防风"), (advice.layering_note, "叠穿"),
    ) if enabled)


def _header(s: _Screen, bundle: WeatherBundle, synthetic: bool, *, summary: bool = False) -> None:
    s.text(bundle.city, (14, 8, 228, 36), 27, minimum=17, bold=True)
    if synthetic:
        s.text("合成数据", (305, 9, 385, 26), 12, bold=True, align="right")
    updated = bundle.generated_at.astimezone(ZoneInfo(bundle.timezone))
    stamp = f"{bundle.window_anchor_date:%Y.%m.%d}   更新 {updated:%H:%M}"
    s.text(stamp, (14, 37, 175 if summary else 246, 51), 12)
    if summary:
        today = bundle.days[2]
        s.text(f"今日 {today.condition.text}  {_range(today)}", (180, 29, 385, 51),
               16, minimum=11, bold=True, align="right")


def _footer(s: _Screen, synthetic: bool) -> None:
    s.line(14, 287, 385, 287)
    s.text("合成预览 · 和风天气字段样例" if synthetic else "天气数据：和风天气",
           (14, 289, 385, 300), 10, minimum=9)


def _outfit_row(s: _Screen, day: DailyWeather, advice: OutfitAdvice | None, top: int, height: int) -> None:
    bottom = top + height
    label = "今天" if day.day_role == "today" else _date(day)
    s.text(label, (15, top, 59, bottom), 12, minimum=11, bold=True)
    alerts = _alerts(advice) if advice else ""
    text_right = 385 if not alerts else 381 - int(s.draw.textlength(alerts, font=_font(11, True)))
    label = "暂无建议"
    if advice:
        full, concise = _garments(advice)
        label = full if s.draw.textlength(full, font=_font(11, False)) <= text_right - 64 else concise
    s.text(label, (64, top, text_right, bottom), 13, minimum=11)
    if alerts:
        s.text(alerts, (text_right + 3, top, 385, bottom), 11, minimum=10, bold=True, align="right")


def _trend_condition(s: _Screen, value: str, x: int) -> None:
    left, right = x + 3, x + 58
    if s.draw.textlength(value, font=_font(10, False)) <= right - left:
        s.text(value, (left, 193, right, 214), 13, minimum=10, align="center")
        return
    split = (len(value) + 1) // 2
    if value[split] in "、，。？！）":
        split += 1
    s.text(value[:split], (left, 192, right, 204), 10, align="center")
    s.text(value[split:], (left, 204, right, 216), 10, align="center")


def _layout_a(s: _Screen, days: tuple[DailyWeather, ...], outfits: OutfitBundle) -> None:
    today = days[2]
    advice = outfits[2].outfit_advice
    s.draw.rectangle((13, 55, 386, 150), outline=0, width=1)
    s.line(130, 64, 130, 141)
    s.text(f"今日  {today.condition.text}", (23, 63, 121, 82), 14, minimum=10, bold=True)
    s.text(_temperature(today.temp_max_c), (22, 84, 121, 121), 38, minimum=27, bold=True)
    s.text(f"最低 {_temperature(today.temp_min_c)}", (23, 124, 121, 143), 14)

    s.text("今日穿着", (143, 62, 375, 79), 13, bold=True)
    if advice:
        s.text(_clothes(advice.upper_body), (143, 80, 374, 107), 20, minimum=15, bold=True)
        lower = "＋".join(_clothes(item) for item in (advice.outerwear, advice.lower_body) if item)
        s.text(lower, (143, 107, 374, 130), 17, minimum=12, bold=True)
        note = "早晚加外套，午间可脱" if advice.layering_note else ""
        other = " · ".join(label for flag, label in (
            (advice.rain_gear, "带伞"), (advice.wind_protection, "防风"),
        ) if flag)
        s.text("  ".join(item for item in (note, other) if item), (143, 131, 374, 146),
               12, minimum=10)
    else:
        s.text("暂无建议", (143, 82, 374, 125), 20, bold=True)

    s.text("历史两天", (15, 155, 124, 173), 12, bold=True)
    s.text("预报四天", (144, 155, 385, 173), 12, bold=True)
    s.text("高／低", (305, 155, 385, 173), 11, align="right")
    s.line(137, 158, 137, 226)
    for i, day in enumerate(days):
        x = 13 + i * 62 + (3 if i >= 2 else 0)
        s.text(_date(day), (x + 3, 176, x + 58, 192), 12, align="center",
               bold=day.day_role == "today")
        _trend_condition(s, day.condition.text, x)
        s.text(_range(day), (x + 3, 215, x + 58, 228), 12, minimum=10, bold=True, align="center")
    s.line(14, 229, 385, 229)
    s.text("未来三天穿着", (15, 230, 385, 244), 12, bold=True)
    for index, (day, outfit) in enumerate(zip(days[3:], outfits[3:], strict=True)):
        _outfit_row(s, day, outfit.outfit_advice, 244 + index * 14, 14)


def _layout_b(s: _Screen, days: tuple[DailyWeather, ...], outfits: OutfitBundle) -> None:
    s.line(14, 54, 385, 54)
    for label, box, align in (
        ("日期", (82, 56, 153, 71), "left"),
        ("天气", (187, 56, 274, 71), "left"),
        ("最高", (286, 56, 331, 71), "right"),
        ("最低", (343, 56, 385, 71), "right"),
    ):
        s.text(label, box, 11, align=align)
    for index, day in enumerate(days):
        top = 72 + index * 19 + (3 if index >= 2 else 0)
        bottom = top + 17
        if index in (0, 2):
            s.text("历史" if index == 0 else "预报", (15, top, 58, bottom), 13, bold=True)
        if index == 2:
            s.line(15, top - 2, 385, top - 2)
            s.text("今天", (135, top, 175, bottom), 11, bold=True)
        s.text(_date(day), (82, top, 132, bottom), 14, bold=index == 2)
        s.text(day.condition.text, (187, top, 278, bottom), 14, minimum=10, bold=index == 2)
        s.text(_temperature(day.temp_max_c), (283, top, 331, bottom), 17, bold=True, align="right")
        s.text(_temperature(day.temp_min_c), (339, top, 385, bottom), 17, align="right")
    s.line(14, 190, 385, 190)
    s.text("今天及未来三天穿着", (15, 192, 385, 207), 13, bold=True)
    for index, (day, outfit) in enumerate(zip(days[2:], outfits[2:], strict=True)):
        _outfit_row(s, day, outfit.outfit_advice, 209 + index * 19, 17)


def render_weather(bundle: WeatherBundle, outfits: OutfitBundle, *,
                   layout: Literal["a", "b"], synthetic: bool = False) -> Image.Image:
    """Lay out precomputed weather and outfit records on a 400×300 1-bit image."""
    if layout not in ("a", "b"):
        raise ValueError("Choose preview layout a or b.")
    _validate_outfits(bundle, outfits)
    screen = _Screen()
    _header(screen, bundle, synthetic, summary=layout == "b")
    (_layout_a if layout == "a" else _layout_b)(screen, bundle.days, outfits)
    _footer(screen, synthetic)
    return screen.image


def _validate_outfits(bundle: WeatherBundle, outfits: OutfitBundle) -> None:
    if tuple(item.date for item in outfits) != tuple(day.date for day in bundle.days):
        raise ValueError("Weather and outfit dates must match in display order.")
    if any(item.outfit_advice is not None and (day.day_role == "history" or item.outfit_advice.date != day.date)
           for day, item in zip(bundle.days, outfits, strict=True)):
        raise ValueError("Outfit advice must match its forecast day.")


_STATUS_LABELS = {
    CacheStatus.FRESH: "正常更新",
    CacheStatus.DELAYED: "数据延迟",
    CacheStatus.EXPIRED: "天气数据过期",
    CacheStatus.WINDOW_STALE: "日期窗口失效",
    CacheStatus.CLOCK_INVALID: "系统时间异常",
    CacheStatus.UNAVAILABLE: "无可用天气数据",
}

_STATUS_DETAILS = {
    CacheStatus.EXPIRED: ("缓存已过期", "刷新天气后可查看穿衣建议。"),
    CacheStatus.WINDOW_STALE: ("天气日期窗口失效", "缓存属于其他日期，请刷新今天的数据。"),
    CacheStatus.CLOCK_INVALID: ("请检查系统时间", "校准时钟后重新获取天气。"),
    CacheStatus.UNAVAILABLE: ("暂无天气", "获取天气后可查看六天趋势和穿衣建议。"),
}

_NO_LINE_START = "、，。？！：；）】＋／"


def _ink_size(s: _Screen, value: str, size: int, bold: bool) -> tuple[int, int]:
    left, top, right, bottom = s.draw.textbbox((0, 0), value, font=_font(size, bold))
    return right - left, bottom - top


def _wrap(s: _Screen, value: str, width: int, size: int, bold: bool) -> list[str] | None:
    lines = []
    while value:
        if _ink_size(s, value, size, bold)[0] <= width:
            return lines + [value]
        fit = 0
        for length in range(1, len(value)):
            if _ink_size(s, value[:length], size, bold)[0] > width:
                break
            if value[length] not in _NO_LINE_START and value[length - 1] not in "（【":
                fit = length
        if fit == 0:
            return None
        # Keep a clothing item intact where possible.
        boundary = value.rfind("＋", 0, fit)
        if boundary >= 0:
            fit = boundary + 1
        lines.append(value[:fit])
        value = value[fit:]
    return lines


def _block(s: _Screen, value: str, box: Box, size: int, minimum: int, *,
           bold: bool = False, align: str = "left", abbreviate: bool = False, gap: int = 1) -> None:
    if not value:
        return
    x, y, right, bottom = box
    for font_size in range(size, minimum - 1, -1):
        lines = _wrap(s, value, right - x, font_size, bold)
        if not lines:
            continue
        if len(lines) > 2:
            if not abbreviate or font_size != minimum:
                continue
            last = lines[1]
            while last and _ink_size(s, last + "…", font_size, bold)[0] > right - x:
                last = last[:-1]
            lines = [lines[0], last + "…"]
        heights = [_ink_size(s, line, font_size, bold)[1] for line in lines]
        height = sum(heights) + gap * (len(lines) - 1)
        if height <= bottom - y:
            top = y + (bottom - y - height) // 2
            for line, ink_height in zip(lines, heights, strict=True):
                s.text(line, (x, top, right, top + ink_height), font_size, bold=bold, align=align)
                top += ink_height + gap
            return
    raise ValueError("Text does not fit its display region.")


def _final_header(s: _Screen, city: str, status: CacheStatus, current_date: date | None,
                  last_updated: datetime | None) -> None:
    s.text(city, (14, 3, 190, 27), 25, minimum=18, bold=True)
    if current_date is not None:
        s.text(f"{current_date:%Y.%m.%d}", (15, 28, 190, 40), 12)
    s.text(_STATUS_LABELS[status], (192, 5, 385, 23), 14, bold=True, align="right")
    if last_updated is not None:
        stamp = last_updated.astimezone(ZoneInfo("Asia/Shanghai"))
        label = "更新" if status == CacheStatus.FRESH else "上次更新"
        when = f"{stamp:%H:%M}" if stamp.date() == current_date else f"{stamp:%m/%d %H:%M}"
        s.text(f"{label} {when}", (192, 25, 385, 40), 12, align="right")
    s.line(14, 41, 385, 41)


def _final_footer(s: _Screen, synthetic: bool) -> None:
    s.line(14, 288, 385, 288)
    s.text("和风天气 QWeather", (15, 289, 231, 300), 9, minimum=8)
    if synthetic:
        s.text("合成数据", (250, 289, 385, 300), 9, minimum=8, align="right")


def _today(s: _Screen, day: DailyWeather, advice: OutfitAdvice | None) -> None:
    s.line(124, 47, 124, 123)
    _block(s, day.condition.text, (15, 45, 116, 72), 15, 11, bold=True, abbreviate=True)
    s.text(_temperature(day.temp_max_c), (14, 72, 117, 108), 43, minimum=30, bold=True)
    s.text(f"最低 {_temperature(day.temp_min_c)}", (15, 108, 117, 123), 14, minimum=12)

    s.text("今日穿衣建议", (136, 46, 385, 62), 13, bold=True)
    if advice is None:
        s.text("暂无建议", (136, 68, 385, 109), 19, bold=True)
        return
    _block(s, _garments(advice)[0], (136, 64, 385, 105), 18, 15, bold=True)
    reminders = []
    if advice.layering_note:
        note = advice.layering_note.replace("午间可脱下外层", "午间可脱")
        if advice.outerwear:
            note = note.replace(f"早晚加穿{advice.outerwear}", "早晚加外层")
        reminders.append(note)
    if advice.rain_gear:
        reminders.append("带伞")
    if advice.wind_protection:
        reminders.append("防风")
    s.text("  ".join(reminders), (136, 106, 385, 123), 13, minimum=11, bold=True)


def _trend(s: _Screen, days: tuple[DailyWeather, ...]) -> None:
    s.line(14, 125, 385, 125)
    s.text("历史", (15, 127, 134, 140), 12, minimum=11, bold=True)
    s.draw.rectangle((140, 126, 198, 140), outline=0)
    s.text("TODAY", (142, 128, 197, 140), 11, bold=True, align="center")
    s.text("预报", (205, 127, 300, 140), 12, minimum=11, bold=True)
    s.text("高／低", (319, 127, 384, 140), 11, align="right")
    for line in (137, 200):
        s.line(line, 127, line, 190)
    for index, day in enumerate(days):
        x = 14 + index * 62
        s.text(_date(day), (x + 2, 142, x + 58, 154), 12, bold=True, align="center")
        _block(s, day.condition.text, (x + 2, 154, x + 58, 178),
               13, 10, align="center", abbreviate=True, gap=0)
        s.text(_temperature(day.temp_max_c), (x + 2, 178, x + 30, 191),
               14, minimum=10, bold=True, align="right")
        s.text(_temperature(day.temp_min_c), (x + 33, 178, x + 59, 191),
               14, minimum=10, align="right")


def _future(s: _Screen, outfits: OutfitBundle) -> None:
    s.line(14, 191, 385, 191)
    s.text("未来三天穿着", (15, 192, 311, 206), 13, minimum=12, bold=True)
    for index, outfit in enumerate(outfits[3:]):
        y = 206 + index * 27
        s.text(outfit.date.strftime("%m/%d"), (15, y, 58, y + 27), 13, bold=True)
        advice = outfit.outfit_advice
        if advice is None:
            s.text("暂无建议", (63, y, 385, y + 27), 13)
            continue
        alerts = _alerts(advice)
        garments = _garments(advice)[0]
        if advice.layering_note and not advice.outerwear:
            garments += f"（{advice.layering_note.partition('，')[0]}）"
        _block(s, garments, (63, y, 310 if alerts else 385, y + 27), 14, 11)
        s.text(alerts.replace(" · ", " "), (314, y, 385, y + 27),
               12, minimum=10, bold=True, align="right")


# Icon side, followed by each row's icon top, label top and slot centers.
_V4_LAYOUT = {
    2: (64, ((122, 193, (124, 276)),)),
    3: (56, ((126, 193, (75, 200, 325)),)),
    4: (40, ((105, 147, (124, 276)), (170, 212, (124, 276)))),
    5: (36, ((107, 147, (75, 200, 325)), (172, 212, (137, 263)))),
    6: (36, ((107, 147, (75, 200, 325)), (172, 212, (75, 200, 325)))),
}
_V4_WEATHER_CENTERS = (39, 99, 162, 225, 289, 352)
_WEEKDAYS = "一二三四五六日"


# Typography 1.0 role settings: size, minimum, bold, baseline.
_V4_TYPE = {
    "city": (21, 12, True, 25),
    "header_date": (13, 12, False, 22),
    "delay": (12, 12, False, 22),
    "update": (12, 11, False, 22),
    "title": (19, 19, True, 100),
    "outfit_empty": (18, 18, False, None),
    "date": (12, 12, False, 252),
    "today": (16, 16, True, 252),
    "weather_text": (11, 10, False, 271),
    "temp": (13, 10, False, 292),
    "today_temp": (15, 10, True, 292),
}
_V4_NOTICE_BOX = (12, 60, 388, 79)
_V4_LABEL_BOTTOM = {147: 168, 193: 217, 212: 233}
_TextRuns = tuple[tuple[str, bool], ...]
_Ink = tuple[Image.Image, int, int]


def _v4_glyph_ink(value: str, font: ImageFont.FreeTypeFont, *, gray: bool,
                  numeric: bool = False) -> _Ink:
    features = ["tnum"] if numeric and font.layout_engine == ImageFont.Layout.RAQM else None
    left, top, right, bottom = font.getbbox(value, anchor="ls", features=features)
    # Keep measurement bearings and leave room for the rasterizer's edge pixels.
    mask = Image.new("L" if gray else "1", (right - left + 6, bottom - top + 6))
    ImageDraw.Draw(mask).text((3 - left, 3 - top), value, font=font, fill=255,
                              anchor="ls", features=features)
    if gray:
        mask = mask.point([0] * 96 + [255] * 160, mode="1")
    box = mask.getbbox()
    if box is None:
        return mask.crop((0, 0, 0, 0)), 0, 0
    return mask.crop(box), left - 3 + box[0], top - 3 + box[1]


def _v4_run_ink(runs: _TextRuns, size: int, *, gray: bool,
                tracking: int = 0) -> _Ink | None:
    pieces = []
    advance = 0.0
    for value, bold in runs:
        font = _font(size, bold)
        mask, dx, dy = _v4_glyph_ink(value, font, gray=gray)
        if mask.width:
            pieces.append((mask, round(advance) + dx, dy))
        advance += font.getlength(value) + tracking
    if not pieces:
        return None
    left = min(x for _, x, _ in pieces)
    top = min(y for _, _, y in pieces)
    right = max(x + mask.width for mask, x, _ in pieces)
    bottom = max(y + mask.height for mask, _, y in pieces)
    combined = Image.new("1", (right - left, bottom - top))
    for mask, x, y in pieces:
        origin = (x - left, y - top)
        covered = combined.crop((*origin, origin[0] + mask.width, origin[1] + mask.height))
        if ImageChops.logical_and(covered, mask).getbbox():
            return None
        combined.paste(255, origin, mask)
    return combined, left, top


class _V4Screen(_Screen):
    def __init__(self, notice_runs: _TextRuns | None):
        super().__init__()
        # The historical V3 preview still uses its original typography.
        self.notice_runs = notice_runs

    @staticmethod
    def _position(ink: _Ink, box: Box, align: str, baseline: int | None) -> Box | None:
        mask, _, dy = ink
        x, y, right, bottom = box
        left = {"left": x, "center": x + (right - x - mask.width) // 2,
                "right": right - mask.width}[align]
        top = y + (bottom - y - mask.height) // 2 if baseline is None else baseline + dy
        if (mask.width and mask.height and x <= left and y <= top
                and left + mask.width <= right and top + mask.height <= bottom):
            return left, top, left + mask.width, top + mask.height
        return None

    def _clear(self, mask: Image.Image, rect: Box) -> bool:
        existing = ImageChops.invert(self.image.crop(rect).convert("L")).convert("1")
        return not ImageChops.logical_and(existing, mask).getbbox()

    def _paste(self, mask: Image.Image, rect: Box, value: str) -> None:
        if not self._clear(mask, rect):
            raise ValueError(f"Text overlaps existing ink: {value}")
        self.image.paste(0, rect[:2], mask)

    def _line(self, value: str, box: Box, size: int, minimum: int, *, bold: bool,
             baseline: int | None, align: str = "left", gray: bool = False, numeric: bool = False,
             tracking: int = 0) -> bool:
        for px in range(size, minimum - 1, -1):
            if tracking:
                ink = _v4_run_ink(tuple((char, bold) for char in value), px, gray=gray, tracking=tracking)
            else:
                ink = _v4_glyph_ink(value, _font(px, bold), gray=gray, numeric=numeric)
            if ink is not None and (rect := self._position(ink, box, align, baseline)):
                self._paste(ink[0], rect, value)
                return True
        return False

    def v4_text(self, role: str, value: str, box: Box, size: int, *,
                minimum: int | None = None, bold: bool = False, align: str = "left") -> None:
        if self.notice_runs is None:
            self.text(value, box, size, minimum=minimum, bold=bold, align=align)
            return
        size, minimum, bold, baseline = _V4_TYPE[role]
        if role == "header_date":
            box = (box[0] + 3, *box[1:])
        elif role == "delay":
            box = (*box[:2], box[2] - 3, box[3])
        if role in ("temp", "today_temp"):
            value = value.replace("-", "−")
        if not self._line(value, box, size, minimum, bold=bold, baseline=baseline, align=align,
                          numeric=role in ("date", "temp", "today_temp"), tracking=int(role == "title")):
            raise ValueError(f"Text does not fit its display region: {value}")

    def v4_summary(self, value: str, box: Box) -> None:
        if self.notice_runs is None:
            _block(self, value, box, 18, 12, bold=True)
            return
        condition, temperature = value.rsplit("  ", 1)
        temperature = temperature.replace("-", "−")
        value = f"{condition}  {temperature}"
        if self._line(value, box, 18, 12, bold=True, baseline=53):
            return
        for px in range(14, 11, -1):
            font = _font(px, True)
            first = _v4_glyph_ink(condition, font, gray=False)
            second = _v4_glyph_ink(temperature, font, gray=False)
            height = first[0].height + 1 + second[0].height
            top = box[1] + (box[3] - box[1] - height) // 2
            first_rect = self._position(first, box, "left", top - first[2])
            second_rect = self._position(second, box, "left", top + first[0].height + 1 - second[2])
            if first_rect and second_rect:
                self._paste(first[0], first_rect, condition)
                self._paste(second[0], second_rect, temperature)
                return
        raise ValueError(f"Text does not fit its display region: {value}")

    def v4_notice(self, value: str, box: Box = _V4_NOTICE_BOX) -> None:
        if not value:
            return
        if self.notice_runs is None:
            self.text(value, box, 15, minimum=12, bold=True)
            return
        for px in range(14, 11, -1):
            regular = _v4_glyph_ink(value, _font(px, False), gray=True)
            rect = self._position(regular, box, "left", 74)
            if rect is None:
                continue
            if any(bold for _, bold in self.notice_runs):
                mixed = _v4_run_ink(self.notice_runs, px, gray=True)
                if mixed is not None and (mixed_rect := self._position(mixed, box, "left", 74)):
                    if self._clear(mixed[0], mixed_rect):
                        self._paste(mixed[0], mixed_rect, value)
                        return
            self._paste(regular[0], rect, value)
            return
        raise ValueError(f"Text does not fit its display region: {value}")

    def v4_garment(self, garment_id: str, name: str, x: int, label_y: int, icon_bottom: int) -> None:
        if self.notice_runs is None:
            font = _font(16, True)
            box = self.draw.textbbox((x, label_y), name, font=font, anchor="mt")
            if x - 54 <= box[0] < box[2] <= x + 54 and icon_bottom <= box[1] < box[3] < 234:
                self.draw.text((x, label_y), name, font=font, fill=0, anchor="mt")
                return
        else:
            box = (x - 54, max(label_y, icon_bottom), x + 54, _V4_LABEL_BOTTOM[label_y])
            if self._line(name, box, 16, 15, bold=False, baseline=label_y + 15, align="center", gray=True):
                return
        raise ValueError(f"Garment label does not fit its V4 slot: {garment_id}")


def _v4_weather_icon(s: _V4Screen, condition: str, x: int, y: int, *, large: bool = False) -> None:
    # These weather symbols are line drawings at screen resolution.
    if condition == "晴":
        radius = 4 if large else 3
        s.draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=0)
        distance = radius + 2
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            s.line(x + dx * distance, y + dy * distance,
                   x + dx * (distance + 1), y + dy * (distance + 1))
        return
    if not any(char in condition for char in "云阴雨雪") or any(char in condition for char in "雹雷"):
        if not large:
            label = condition if len(condition) <= 4 else condition[:3] + "…"
            s.v4_text("weather_text", label, (x - 27, y - 9, x + 27, y + 9), 11, minimum=9, align="center")
        return
    half = 10 if large else 7
    if condition in ("多云", "少云", "晴间多云"):
        sun_x, sun_y = x - half + 2, y - 4
        s.draw.ellipse((sun_x - 3, sun_y - 3, sun_x + 3, sun_y + 3), outline=0)
        for dx, dy in ((-5, 0), (-4, -4), (0, -5), (4, -4)):
            s.draw.point((sun_x + dx, sun_y + dy), fill=0)
    s.draw.rounded_rectangle((x - half, y - 2, x + half, y + 4), radius=3, fill=1, outline=0)
    s.draw.arc((x - 5, y - 6, x + 4, y + 1), 180, 360, fill=0)
    s.draw.line((x - 4, y - 2, x + 3, y - 2), fill=1)
    if "雨" in condition:
        s.line(x - 3, y + 6, x - 4, y + 7)
        if "雪" not in condition:
            s.line(x + 2, y + 6, x + 1, y + 7)
    if "雪" in condition:
        s.draw.point((x + 4, y + 7), fill=0)
        if "雨" not in condition:
            s.draw.point([(x - 4, y + 7), (x, y + 6)], fill=0)


def _v4_extreme(value: float | None) -> str:
    return "—" if value is None else str(round(value))


def _v4_weather(s: _V4Screen, bundle: WeatherBundle, status: CacheStatus, notice: str) -> None:
    today = bundle.days[2]
    day = today.date
    s.v4_text("city", bundle.city, (12, 5, 65, 29), 20, minimum=12, bold=True)
    s.v4_text("header_date", f"{day.month}月{day.day}日 · 周{_WEEKDAYS[day.weekday()]}",
           (65, 6, 244, 29), 14)
    when = bundle.generated_at.astimezone(ZoneInfo("Asia/Shanghai"))
    updated = "更新" if status == CacheStatus.FRESH else "上次更新"
    if status == CacheStatus.DELAYED:
        s.v4_text("delay", "数据延迟", (235, 6, 307, 29), 12, align="right")
    s.v4_text("update", f"{updated} {when:%H:%M}", (309, 6, 388, 29), 13, minimum=11, align="right")
    s.line(12, 33, 387, 33)
    _v4_weather_icon(s, today.condition.text, 24, 46, large=True)
    low = _v4_extreme(today.temp_min_c)
    high = _v4_extreme(today.temp_max_c)
    condition = today.condition.text
    temperatures = f"  {low} 至 {high}°C"
    summary = condition + temperatures
    width = 388 - 44
    if _ink_size(s, summary, 12, True)[0] > width:
        # Shorten only the condition so the day's temperature range stays visible.
        end = 0
        while (end < len(condition)
               and _ink_size(s, condition[:end + 1] + "…" + temperatures, 12, True)[0] <= width):
            end += 1
        summary = condition[:end] + "…" + temperatures
    s.v4_summary(summary, (44, 34, 388, 60))
    s.v4_notice(notice)
    s.v4_text("title", "今日穿搭", (12, 80, 388, 105), 20, bold=True)

    s.line(12, 234, 387, 234)
    for index, (x, weather) in enumerate(zip(_V4_WEATHER_CENTERS, bundle.days, strict=True)):
        is_today = index == 2
        s.v4_text("today" if is_today else "date", "今天" if is_today else _date(weather), (x - 27, 236, x + 27, 258),
               17 if is_today else 12, bold=True, align="center")
        _v4_weather_icon(s, weather.condition.text, x, 267, large=is_today)
        low = _v4_extreme(weather.temp_min_c)
        high = _v4_extreme(weather.temp_max_c)
        s.v4_text("today_temp" if is_today else "temp", f"{low}~{high}°", (x - 29, 276, x + 29, 300), 16 if is_today else 12,
               minimum=10, bold=is_today, align="center")


def _render_v4(bundle: WeatherBundle, ids: tuple[str, ...], availability: str,
               status: CacheStatus, notice: str, *, notice_runs: _TextRuns | None = None) -> Image.Image:
    screen = _V4Screen(notice_runs)
    _v4_weather(screen, bundle, status, notice)
    if not ids:
        message = "今日穿搭不适用" if availability == "not_applicable" else "暂无穿搭建议"
        screen.v4_text("outfit_empty", message, (12, 107, 388, 233), 19, bold=True, align="center")
        return screen.image
    resolver = garment_resolver()
    size, rows = _V4_LAYOUT[len(ids)]
    slots = ((x, icon_y, label_y) for icon_y, label_y, centers in rows for x in centers)
    for garment_id, (x, icon_y, label_y) in zip(ids, slots, strict=True):
        screen.image.paste(resolver.load_icon(garment_id, size), (x - size // 2, icon_y))
        name = resolver.name(garment_id)
        screen.v4_garment(garment_id, name, x, label_y, icon_y + size)
    return screen.image


def render_production_v4_screen(bundle: WeatherBundle, recommendations: Sequence[Mapping], *,
                                status: CacheStatus) -> Image.Image:
    """Render the current day only after validating the complete V4 window."""
    validate_v4_window(bundle.days, recommendations)
    status = CacheStatus(status)
    if not CachedWeather(status, bundle).allows_advice:
        return render_unavailable_screen(status=status, city=bundle.city,
                                         last_updated=bundle.generated_at)
    today = recommendations[2]
    outfit = today["outfit"]
    ids = tuple(item for slot in OUTFIT_SLOTS for item in outfit[slot]) if outfit is not None else ()
    labels = {"wind_protection": "防风", "rain_protection": "防雨"}
    gaps = today["unmet_needs"]
    runs = []
    if gaps:
        runs.append(("防护缺口：", False))
        for index, gap in enumerate(gaps):
            if index:
                runs.append(("、", False))
            runs.append((labels[gap], True))
    if "down_jacket" in ids and "shell_jacket" in ids:
        runs.append((" · 极冷大风时可叠穿" if runs else "极冷大风时可叠穿", False))
    return _render_v4(bundle, ids, today["availability"], status,
                      "".join(value for value, _ in runs), notice_runs=tuple(runs))


def render_weather_screen(bundle: WeatherBundle, outfits: OutfitBundle | None = None, *,
                          status: CacheStatus, current_date: date | None = None, synthetic: bool = False,
                          recommendation: Mapping | None = None, weather_notice: str = "") -> Image.Image:
    """Render V2 A v4 from a daily Contract, or the legacy A+ from V1 advice."""
    status = CacheStatus(status)
    if recommendation is not None and outfits is not None:
        raise ValueError("Supply either a V2 recommendation or V1 outfit advice.")
    ids = display_garment_ids(recommendation) if recommendation is not None else ()
    if not CachedWeather(status, bundle).allows_advice:
        return render_unavailable_screen(status=status, city=bundle.city, current_date=current_date,
                                         last_updated=bundle.generated_at, synthetic=synthetic)
    if current_date is not None and current_date != bundle.window_anchor_date:
        raise ValueError("Usable weather must match the current screen date.")
    if recommendation is not None:
        return _render_v4(bundle, ids, recommendation["availability"], status, weather_notice)
    if outfits is None:
        raise ValueError("A usable cache status requires a recommendation or outfit advice.")
    _validate_outfits(bundle, outfits)
    screen = _Screen()
    _final_header(screen, bundle.city, status, current_date or bundle.window_anchor_date, bundle.generated_at)
    _today(screen, bundle.days[2], outfits[2].outfit_advice)
    _trend(screen, bundle.days)
    _future(screen, outfits)
    _final_footer(screen, synthetic)
    return screen.image


def render_unavailable_screen(*, status: CacheStatus = CacheStatus.UNAVAILABLE, city: str = "杭州",
                              current_date: date | None = None, last_updated: datetime | None = None,
                              synthetic: bool = False) -> Image.Image:
    """Show an explicit status page without weather or outfit values."""
    status = CacheStatus(status)
    if status not in _STATUS_DETAILS:
        raise ValueError("A usable cache status requires weather data.")
    screen = _Screen()
    if status == CacheStatus.CLOCK_INVALID:
        current_date = None
    _final_header(screen, city, status, current_date, last_updated)
    heading, detail = _STATUS_DETAILS[status]
    screen.draw.rectangle((14, 76, 385, 203), outline=0)
    screen.line(33, 103, 33, 173)
    screen.text(heading, (49, 104, 367, 144), 28, minimum=22, bold=True)
    screen.text(detail, (49, 154, 367, 179), 15, minimum=13)
    _final_footer(screen, synthetic)
    return screen.image



def render_cached_v2_screen(
    weather: CachedWeather,
    recommend: Callable[[CachedWeather], Sequence[Mapping[str, object]]],
    *,
    current_date: date | None = None,
    city: str = "杭州",
    synthetic: bool = False,
    weather_notice: str = "",
) -> Image.Image:
    """Render today's V2 outfit from the same cache snapshot supplied to its producer."""
    bundle = weather.bundle
    if bundle is None or not weather.allows_advice:
        return render_unavailable_screen(
            status=weather.status,
            city=bundle.city if bundle is not None else city,
            current_date=current_date,
            last_updated=bundle.generated_at if bundle is not None else None,
            synthetic=synthetic,
        )
    if current_date is not None and current_date != bundle.window_anchor_date:
        raise ValueError("Usable weather must match the current screen date.")

    recommendations = recommend(weather)
    validate_recommendation_window(bundle.days, recommendations)
    return render_weather_screen(
        bundle, status=weather.status, current_date=current_date, synthetic=synthetic,
        recommendation=recommendations[2], weather_notice=weather_notice,
    )
