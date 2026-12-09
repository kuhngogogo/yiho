"""Deterministic outfit advice for usable current and forecast weather."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date
from typing import Iterable

from .cache import CachedWeather
from .models import DailyWeather

RULE_VERSION = "1.0"
UPPER_BODY = (
    (28, "透气短袖"),
    (24, "短袖或薄长袖"),
    (18, "长袖衬衫或薄卫衣"),
    (12, "卫衣或针织衫"),
    (8, "厚卫衣或毛衣"),
    (-math.inf, "保暖内搭＋厚毛衣"),
)
OUTERWEAR = (
    (20, None),
    (16, "薄外套或开衫"),
    (12, "夹克或薄外套"),
    (8, "保暖外套"),
    (4, "厚外套"),
    (-math.inf, "羽绒服或厚棉服"),
)
LIGHT_PANTS_MIN = 18
WARM_PANTS_BELOW = 10
SHORTS_MAX = 28
LAYERING_DELTA = 10
UMBRELLA_PROBABILITY = 0.4
UMBRELLA_AMOUNT_MM = 0.1
WIND_SPEED_MS = 6
GUST_SPEED_MS = 9
PRECIPITATION_TEXT = ("雨", "雪", "雷暴")


@dataclass(frozen=True, slots=True)
class OutfitAdvice:
    date: date
    rule_version: str
    summary: str
    upper_body: str
    outerwear: str | None
    lower_body: str
    rain_gear: str | None
    wind_protection: str | None
    layering_note: str | None
    reasons: tuple[str, ...]
    data_quality_notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OutfitDay:
    date: date
    outfit_advice: OutfitAdvice | None


OutfitBundle = tuple[OutfitDay, ...]


def recommend_outfits(weather: CachedWeather) -> OutfitBundle:
    """Keep the six dates and leave advice empty for history or unusable cache."""
    if weather.bundle is None:
        return ()
    return tuple(
        OutfitDay(day.date, _recommend(day) if weather.allows_advice else None)
        for day in weather.bundle.days
    )


def outfits_to_json(days: Iterable[OutfitDay]) -> str:
    def date_value(value):
        if isinstance(value, date):
            return value.isoformat()
        raise TypeError("Unexpected value in outfit advice.")

    return json.dumps([asdict(day) for day in days], default=date_value, ensure_ascii=False, allow_nan=False)


def _recommend(day: DailyWeather) -> OutfitAdvice | None:
    detail = day.forecast_detail
    high, low = day.temp_max_c, day.temp_min_c
    if (day.day_role not in ("today", "future") or day.data_kind != "forecast" or detail is None
            or high is None or low is None or not math.isfinite(high) or not math.isfinite(low) or high < low):
        return None

    upper = next(clothes for threshold, clothes in UPPER_BODY if high >= threshold)
    outer = next(clothes for threshold, clothes in OUTERWEAR if low >= threshold)
    if low >= LIGHT_PANTS_MIN:
        lower = "普通长裤（也可选短裤）" if high >= SHORTS_MAX else "普通长裤"
    elif low >= WARM_PANTS_BELOW:
        lower = "长裤"
    else:
        lower = "加绒长裤或保暖裤"

    reasons = [f"最高温 {high:g}℃，上身选{upper}。",
               f"最低温 {low:g}℃，{('加' + outer) if outer else '通常无需外套'}，下身选{lower}。"]
    notes = []
    periods = (detail.daytime, detail.nighttime)
    rain_reasons = []
    for label, period in zip(("白天", "夜间"), periods, strict=True):
        probability = period.precip_probability
        amount = period.precip_mm
        if probability is None:
            notes.append(f"{label}降水概率缺失，按可用降水量和天气状况判断。")
        elif probability >= UMBRELLA_PROBABILITY:
            rain_reasons.append(f"{label}降水概率 {probability:.0%}")
        if amount is not None and amount > UMBRELLA_AMOUNT_MM:
            rain_reasons.append(f"{label}降水量 {amount:g} mm")
        condition = period.condition.text.replace("无雨", "").replace("无雪", "")
        if any(marker in condition for marker in PRECIPITATION_TEXT):
            rain_reasons.append(f"{label}{period.condition.text}")
    rain = "雨伞" if rain_reasons else None
    if rain_reasons:
        reasons.append(f"{'、'.join(rain_reasons)}，带雨伞。")

    winds = [period.wind_speed_ms for period in periods if period.wind_speed_ms is not None]
    gusts = [period.wind_gust_ms for period in periods if period.wind_gust_ms is not None]
    wind_protection = None
    if not winds:
        notes.append("持续风速缺失，未应用防风规则。")
    else:
        if len(winds) < len(periods):
            notes.append("部分持续风速缺失，按已知时段判断。")
        wind_reasons = []
        if max(winds) >= WIND_SPEED_MS:
            wind_reasons.append(f"持续风速最高 {max(winds):g} m/s")
            wind_protection = "增加防风外套"
        if gusts and max(gusts) >= GUST_SPEED_MS:
            wind_reasons.append(f"阵风最高 {max(gusts):g} m/s")
            wind_protection = "加强防风，选防风外套并扣合领口"
        if wind_protection:
            outer = f"{outer}（选防风款）" if outer else "防风外套"
            reasons.append(f"{'、'.join(wind_reasons)}，{wind_protection}。")
    if len(gusts) < len(periods):
        notes.append("部分阵风数据缺失，阵风判断限于已知时段。"
                     if gusts else "阵风数据缺失。")
    if any(period.precip_mm is None for period in periods):
        notes.append("部分时段降水量缺失，保留空值。")

    layering = None
    if high - low >= LAYERING_DELTA:
        layering = f"早晚加穿{outer or '薄外套'}，午间可脱下外层"
        reasons.append(f"昼夜温差 {high - low:g}℃，采用可穿脱的叠穿。")

    summary = "＋".join(item for item in (upper, outer, lower) if item is not None)
    if layering:
        summary += f"，{layering}"
    if rain:
        summary += "，带雨伞"
    if wind_protection and gusts and max(gusts) >= GUST_SPEED_MS:
        summary += "，外套扣合领口"
    return OutfitAdvice(day.date, RULE_VERSION, summary, upper, outer, lower, rain,
                        wind_protection, layering, tuple(reasons), tuple(notes))
