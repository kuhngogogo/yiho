"""Evaluate daily weather needs without choosing garments or supplying calibration defaults."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Literal, get_args

from .cache import CachedWeather
from .models import Condition, DailyWeather, DayRole, ForecastDetail, ForecastPeriod
from .recommendation_contract import RECOMMENDATION_SCHEMA_VERSION

ThermalLevel = Literal["T1", "T2", "T3", "T4", "T5", "T6"]


class Need(StrEnum):
    REQUIRED = "required"
    NOT_REQUIRED = "not_required"
    UNKNOWN = "unknown"


NegativeCoverage = Callable[[ForecastPeriod, tuple[Need, ...]], bool]


class RainCondition(StrEnum):
    """Evidence from an explicitly supplied period condition and conflict policy."""

    RAIN = "rain"
    NO_RAIN = "no_rain"
    SNOW = "snow"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class RequirementRules:
    """Inject calibrated rules. An absent rule or predicate result means unknown."""

    thermal_level: Callable[[float, float], ThermalLevel | None] | None = None
    temperature_range: Callable[[float], bool | None] | None = None
    sustained_wind: Callable[[float], bool | None] | None = None
    gust: Callable[[float], bool | None] | None = None
    # Qualify each numeric rain signal separately, including its condition context.
    rain_probability: Callable[[float, Condition], bool | None] | None = None
    rain_amount: Callable[[float, Condition], bool | None] | None = None
    rain_condition: Callable[[ForecastPeriod], RainCondition] | None = None
    wind_negative_coverage: NegativeCoverage | None = None
    rain_negative_coverage: NegativeCoverage | None = None
    extreme_cold: Callable[[float, float], bool | None] | None = None
    strong_wind: Callable[[ForecastDetail], bool | None] | None = None


@dataclass(frozen=True, slots=True)
class PeriodRequirements:
    weather: ForecastPeriod
    sustained_wind: Need
    gust: Need
    rain_probability: Need
    rain_amount: Need
    rain_condition: RainCondition
    wind_protection: Need
    rain_protection: Need


@dataclass(frozen=True, slots=True)
class DailyRequirements:
    date: date
    day_role: DayRole
    thermal_level: ThermalLevel | None = None
    delta_c: float | Decimal | None = None
    temperature_range: Need = Need.UNKNOWN
    daytime: PeriodRequirements | None = None
    nighttime: PeriodRequirements | None = None
    wind_protection: Need = Need.UNKNOWN
    rain_protection: Need = Need.UNKNOWN
    extreme_cold: Need = Need.UNKNOWN
    strong_wind: Need = Need.UNKNOWN
    temp_max_c: float | Decimal | None = None
    temp_min_c: float | Decimal | None = None

    @property
    def special_layering_allowed(self) -> bool:
        return self.extreme_cold is Need.REQUIRED and self.strong_wind is Need.REQUIRED

    def contract_fields(self) -> dict[str, object]:
        """Project V3 weather fields for F2 to combine with its recommendation."""
        weather_needs = None if self.daytime is None else {
            "wind_protection": self.wind_protection.value,
            "rain_protection": self.rain_protection.value,
        }
        return {
            "schema_version": RECOMMENDATION_SCHEMA_VERSION,
            "date": self.date.isoformat(),
            "day_role": self.day_role,
            "thermal_level": self.thermal_level,
            "weather_needs": weather_needs,
        }


def _need(result: bool | None) -> Need:
    if result is True:
        return Need.REQUIRED
    if result is False:
        return Need.NOT_REQUIRED
    if result is None:
        return Need.UNKNOWN
    raise ValueError(f"Expected True, False or None from a weather rule, got {result!r}.")


def _period_need(signals: tuple[Need, ...], period: ForecastPeriod,
                 negative_coverage: NegativeCoverage | None) -> Need:
    if Need.REQUIRED in signals:
        return Need.REQUIRED
    if Need.NOT_REQUIRED in signals and negative_coverage and negative_coverage(period, signals) is True:
        return Need.NOT_REQUIRED
    return Need.UNKNOWN


def _daily_need(daytime: Need, nighttime: Need) -> Need:
    if Need.REQUIRED in (daytime, nighttime):
        return Need.REQUIRED
    if daytime is nighttime is Need.NOT_REQUIRED:
        return Need.NOT_REQUIRED
    return Need.UNKNOWN


def _period_requirements(period: ForecastPeriod, rules: RequirementRules) -> PeriodRequirements:
    sustained = _need(rules.sustained_wind(period.wind_speed_ms)
                      if rules.sustained_wind and period.wind_speed_ms is not None else None)
    gust = _need(rules.gust(period.wind_gust_ms)
                 if rules.gust and period.wind_gust_ms is not None else None)
    probability = _need(rules.rain_probability(period.precip_probability, period.condition)
                        if rules.rain_probability and period.precip_probability is not None else None)
    amount = _need(rules.rain_amount(period.precip_mm, period.condition)
                   if rules.rain_amount and period.precip_mm is not None else None)
    condition = rules.rain_condition(period) if rules.rain_condition else RainCondition.UNKNOWN
    if not isinstance(condition, RainCondition):
        raise ValueError(f"Expected a RainCondition from the weather rule, got {condition!r}.")
    # Pure snow never supplies positive rain evidence by itself.
    condition_signal = {
        RainCondition.RAIN: Need.REQUIRED,
        RainCondition.NO_RAIN: Need.NOT_REQUIRED,
    }.get(condition, Need.UNKNOWN)
    wind = _period_need((sustained, gust), period, rules.wind_negative_coverage)
    # The supplied condition policy can flag an unresolved, same-period conflict.
    rain = Need.UNKNOWN if condition is RainCondition.CONFLICT else _period_need(
        (probability, amount, condition_signal), period, rules.rain_negative_coverage,
    )
    return PeriodRequirements(period, sustained, gust, probability, amount, condition, wind, rain)


def evaluate_day(day: DailyWeather, rules: RequirementRules = RequirementRules()) -> DailyRequirements:
    """Evaluate a validated model day, using both extrema for the thermal rule."""
    if day.forecast_detail is None:
        return DailyRequirements(day.date, day.day_role)

    high, low = day.temp_max_c, day.temp_min_c
    has_temperatures = high is not None and low is not None
    thermal_level = rules.thermal_level(high, low) if has_temperatures and rules.thermal_level else None
    if thermal_level is not None and thermal_level not in get_args(ThermalLevel):
        raise ValueError(f"Invalid thermal level from the weather rule: {thermal_level!r}.")
    delta = None
    if has_temperatures:
        delta = (decimal_temperature(high) - decimal_temperature(low)
                 if isinstance(high, Decimal) or isinstance(low, Decimal) else high - low)
    forecast = day.forecast_detail
    daytime = _period_requirements(forecast.daytime, rules)
    nighttime = _period_requirements(forecast.nighttime, rules)
    return DailyRequirements(
        date=day.date,
        day_role=day.day_role,
        thermal_level=thermal_level,
        delta_c=delta,
        temperature_range=_need(rules.temperature_range(delta)
                                if delta is not None and rules.temperature_range else None),
        daytime=daytime,
        nighttime=nighttime,
        wind_protection=_daily_need(daytime.wind_protection, nighttime.wind_protection),
        rain_protection=_daily_need(daytime.rain_protection, nighttime.rain_protection),
        extreme_cold=_need(rules.extreme_cold(high, low) if has_temperatures and rules.extreme_cold else None),
        strong_wind=_need(rules.strong_wind(forecast) if rules.strong_wind else None),
        temp_max_c=high,
        temp_min_c=low,
    )


def evaluate_requirements(
    weather: CachedWeather, rules: RequirementRules = RequirementRules(),
) -> tuple[DailyRequirements, ...]:
    """Evaluate one usable cached snapshot in date order. No usable window yields no needs."""
    if weather.bundle is None or not weather.allows_advice:
        return ()
    return tuple(evaluate_day(day, rules) for day in weather.bundle.days)


_A2_LEVELS = ((30, 22, "T1"), (25, 17, "T2"), (20, 10, "T3"), (13, 4, "T4"), (6, -2, "T5"))
_EXPLICIT_RAIN = frozenset(("阵雨", "强阵雨", "雷阵雨", "强雷阵雨", "小雨", "中雨", "大雨", "暴雨",
                            "大暴雨", "特大暴雨", "毛毛雨", "细雨", "小到中雨", "中到大雨", "大到暴雨"))
_CLEAR = frozenset(("晴", "少云"))
_PURE_SNOW = frozenset(("小雪", "中雪", "大雪", "暴雪", "阵雪", "小到中雪", "中到大雪", "大到暴雪"))
_RAIN_CODES = frozenset(str(code) for code in (*range(300, 319), 399) if code not in (304, 313))
_SNOW_CODES = frozenset(("400", "401", "402", "403", "407", "408", "409", "410", "499"))
_MIXED_CODES = frozenset(("304", "313", "404", "405", "406"))


def decimal_temperature(value: float | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _a2_level(high: float, low: float) -> ThermalLevel:
    high_c, low_c = decimal_temperature(high), decimal_temperature(low)
    return next((level for minimum_high, minimum_low, level in _A2_LEVELS
                 if high_c >= minimum_high and low_c >= minimum_low), "T6")


def _production_rain_condition(period: ForecastPeriod) -> RainCondition:
    label = period.condition.text.strip()
    if label in _EXPLICIT_RAIN:
        return RainCondition.RAIN
    if label in _PURE_SNOW:
        return RainCondition.SNOW
    if label in _CLEAR:
        if period.precip_mm is not None and period.precip_mm > 0.1:
            return RainCondition.CONFLICT
        return RainCondition.NO_RAIN
    return RainCondition.UNKNOWN


def _production_rain_numeric(value: float, condition: Condition, threshold: float,
                             *, inclusive: bool) -> bool | None:
    positive = value >= threshold if inclusive else value > threshold
    label = condition.text.strip()
    if label in _EXPLICIT_RAIN:
        return positive
    if label in _CLEAR and not positive:
        return False
    return None


def _complete_negative(_period: ForecastPeriod, signals: tuple[Need, ...]) -> bool:
    return all(signal is Need.NOT_REQUIRED for signal in signals)


def _strong_wind(detail: ForecastDetail) -> bool | None:
    signals = [
        None if value is None else value >= threshold
        for period in (detail.daytime, detail.nighttime)
        for value, threshold in ((period.wind_speed_ms, 10), (period.wind_gust_ms, 15))
    ]
    return True if True in signals else (None if None in signals else False)


PRODUCTION_RULES = RequirementRules(
    thermal_level=_a2_level,
    sustained_wind=lambda value: value >= 6,
    gust=lambda value: value >= 9,
    rain_probability=lambda value, condition: _production_rain_numeric(value, condition, 0.4, inclusive=True),
    rain_amount=lambda value, condition: _production_rain_numeric(value, condition, 0.1, inclusive=False),
    rain_condition=_production_rain_condition,
    wind_negative_coverage=_complete_negative,
    rain_negative_coverage=_complete_negative,
    extreme_cold=lambda high, low: decimal_temperature(high) <= 2 and decimal_temperature(low) <= -5,
    strong_wind=_strong_wind,
)


def evaluate_production_day(day: DailyWeather) -> DailyRequirements:
    """Apply approved F1 thresholds to one snapshot, including the exact temperature-range comparison."""
    needs = evaluate_day(day, PRODUCTION_RULES)
    if needs.daytime is not None and needs.nighttime is not None:
        daytime = _apply_production_precipitation(needs.daytime)
        nighttime = _apply_production_precipitation(needs.nighttime)
        needs = replace(needs, daytime=daytime, nighttime=nighttime,
                        rain_protection=_daily_need(daytime.rain_protection, nighttime.rain_protection))
    high, low = needs.temp_max_c, needs.temp_min_c
    if high is None or low is None:
        return needs
    delta = Fraction(decimal_temperature(high)) - Fraction(decimal_temperature(low))
    return replace(needs, temperature_range=_need(delta >= 10))


def _apply_production_precipitation(period: PeriodRequirements) -> PeriodRequirements:
    weather = period.weather
    code, kind = weather.condition.code, weather.precipitation_type
    label = weather.condition.text.strip()
    rain_code = code in _RAIN_CODES or code is None and label in _EXPLICIT_RAIN
    clear = code in ("100", "102") or code is None and label in _CLEAR
    snow = code in _SNOW_CODES or code is None and label in _PURE_SNOW
    mixed = code in _MIXED_CODES or code is None and label in ("雨夹雪", "冻雨", "冰粒")
    amount, probability = weather.precip_mm, weather.precip_probability
    amount_high = amount is not None and amount > 0.1
    probability_high = probability is not None and probability >= 0.4

    conflict = (
        clear and (amount_high or kind == "rain" and probability_high)
        or rain_code and kind in ("none", "snow", "ice", "mixed")
        or (snow or mixed) and kind == "rain"
        or kind == "none" and (amount_high or probability_high)
        or rain_code and label in (_CLEAR | _PURE_SNOW | {"雨夹雪", "冻雨", "冰粒"})
        or (clear or snow or mixed) and label in _EXPLICIT_RAIN
    )
    explicit_rain = rain_code and kind in (None, "unknown", "rain")
    rain_context = explicit_rain or kind == "rain"
    dry_context = clear and kind in (None, "unknown", "none") or kind == "none" and not (snow or mixed)
    numeric_context = not (conflict or snow or mixed or kind in ("snow", "ice", "mixed"))
    probability_need = _need(probability_high if probability is not None and numeric_context
                             and (rain_context or dry_context and not probability_high) else None)
    amount_need = _need(amount_high if amount is not None and numeric_context
                        and (rain_context or dry_context and not amount_high) else None)
    condition = RainCondition.UNKNOWN
    if conflict:
        condition = RainCondition.CONFLICT
    elif explicit_rain:
        condition = RainCondition.RAIN
    elif snow:
        condition = RainCondition.SNOW
    elif dry_context and numeric_context:
        condition = RainCondition.NO_RAIN
    if conflict:
        need = Need.UNKNOWN
    elif explicit_rain or Need.REQUIRED in (probability_need, amount_need):
        need = Need.REQUIRED
    elif probability_need is amount_need is Need.NOT_REQUIRED:
        need = Need.NOT_REQUIRED
    else:
        need = Need.UNKNOWN
    return replace(period, rain_probability=probability_need, rain_amount=amount_need,
                   rain_condition=condition, rain_protection=need)


def weather_reason_codes(needs: DailyRequirements) -> list[str]:
    reasons = ["temperature"] if needs.thermal_level is not None else []
    if needs.wind_protection is Need.REQUIRED:
        for signal, code in (("sustained_wind", "wind"), ("gust", "gust")):
            if any(period is not None and getattr(period, signal) is Need.REQUIRED
                   for period in (needs.daytime, needs.nighttime)):
                reasons.append(code)
    if needs.rain_protection is Need.REQUIRED:
        reasons.append("precipitation")
    if needs.temperature_range is Need.REQUIRED:
        reasons.append("temperature_range")
    return reasons


def weather_quality_notes(needs: DailyRequirements) -> list[dict[str, str]]:
    """Use retained observations only where the daily protection assessment remains unresolved."""
    periods = tuple(period for period in (needs.daytime, needs.nighttime) if period is not None)
    notes = []
    if needs.wind_protection is Need.UNKNOWN:
        for field, signal in (("wind_speed_ms", "wind"), ("wind_gust_ms", "gust")):
            if any(period.wind_protection is Need.UNKNOWN and getattr(period.weather, field) is None
                   for period in periods):
                notes.append({"code": "observation_missing", "signal": signal})
    if needs.rain_protection is Need.UNKNOWN:
        if any((period.rain_condition is RainCondition.NO_RAIN
                or period.weather.precipitation_type == "rain" and period.rain_condition is RainCondition.UNKNOWN)
               and period.rain_protection is Need.UNKNOWN
               and (period.weather.precip_mm is None or period.weather.precip_probability is None)
               for period in periods):
            notes.append({"code": "observation_missing", "signal": "precipitation"})
        if any(period.rain_condition is RainCondition.CONFLICT for period in periods):
            notes.append({"code": "evidence_conflict", "signal": "precipitation"})
    return notes
